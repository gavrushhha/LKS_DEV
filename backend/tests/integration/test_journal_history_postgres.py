"""История журнала: реальные SQL-фильтры, роли и курсорная пагинация."""

import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import User, get_current_user
from app.integrations.access import AccessClient
from app.main import app
from app.models.journal import Attendance, AuditRecord, Grade, Lesson, Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.models.tandem_outbox import TandemOutbox

pytestmark = pytest.mark.integration
CONTRACT = yaml.safe_load((Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_bytes())


@pytest.fixture
async def history_data(monkeypatch):
    """Подготовить старый аудит, полные снимки и чужую дисциплину в откатываемой БД."""
    dsn = os.getenv("LKS_T103_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную PostgreSQL в LKS_T103_TEST_DSN с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL *_test")
    engine = create_async_engine(dsn)
    h = SimpleNamespace(
        teacher=uuid4(),
        other_teacher=uuid4(),
        student=uuid4(),
        other_student=uuid4(),
        offering=uuid4(),
        foreign=uuid4(),
        lesson=uuid4(),
        grade=uuid4(),
        attendance=uuid4(),
        group=str(uuid4().int % 10**15 + 1),
        other_group=str(uuid4().int % 10**15 + 1),
        records={},
    )
    h.when = datetime(2026, 12, 1, 10, tzinfo=UTC)
    h.path = f"/api/v1/journal/offerings/{h.offering}/history"
    h.provider = AsyncMock(has_access=AsyncMock(return_value=True))

    def add(label, entity, identifier, action, *, before=None, after=None, when=None, actor=None):
        record = AuditRecord(
            id=uuid4(),
            entity=entity,
            entity_id=identifier,
            action=action,
            actor_id=actor or h.teacher,
            before=before,
            after=after,
            created_at=when or h.when,
        )
        h.records[label] = record
        return record

    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            h.sessions = async_sessionmaker(
                connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            async with h.sessions.begin() as session:
                await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
                session.add_all([ScheduleGroup(source_id=h.group), ScheduleGroup(source_id=h.other_group)])
                await session.flush()
                session.add_all(
                    [
                        Offering(
                            id=h.offering,
                            teacher_id=h.teacher,
                            group_id=h.group,
                            curriculum_unit_id=uuid4(),
                            period_id=uuid4(),
                        ),
                        Offering(
                            id=h.foreign,
                            teacher_id=h.other_teacher,
                            group_id=h.other_group,
                            curriculum_unit_id=uuid4(),
                            period_id=uuid4(),
                        ),
                    ]
                )
                await session.flush()
                session.add(
                    Lesson(
                        id=h.lesson,
                        offering_id=h.offering,
                        date=date(2026, 12, 1),
                        pair_number=1,
                        lesson_type="practice",
                        extra=True,
                    )
                )
                await session.flush()
                session.add(
                    Grade(
                        id=h.grade,
                        offering_id=h.offering,
                        lesson_id=h.lesson,
                        student_id=h.student,
                        value="5",
                        grade_type="current",
                        weight=1,
                        created_by=h.teacher,
                        created_at=h.when,
                        updated_at=h.when,
                        deleted_at=h.when + timedelta(days=1),
                    )
                )
                session.add(
                    Attendance(
                        id=h.attendance,
                        lesson_id=h.lesson,
                        student_id=h.student,
                        status="late",
                        deleted_at=h.when + timedelta(days=1),
                    )
                )
                session.add_all(
                    [
                        add("created", "grade", h.grade, "created", after={"value": "4"}),
                        add(
                            "updated",
                            "grade",
                            h.grade,
                            "updated",
                            before={"value": "4"},
                            after={"value": "5"},
                        ),
                        add(
                            "deleted",
                            "grade",
                            h.grade,
                            "deleted",
                            when=h.when.replace(hour=23, minute=59, second=59, microsecond=999999),
                            before={
                                "value": "5",
                                "student_id": str(h.student),
                                "offering_id": str(h.offering),
                            },
                            after={"reason": "Ошибочная запись", "deleted_at": h.when.isoformat()},
                        ),
                        add(
                            "attendance",
                            "attendance",
                            h.attendance,
                            "created",
                            when=h.when + timedelta(days=1),
                            after={
                                "status": "present",
                                "lesson_id": str(h.lesson),
                                "student_id": str(h.student),
                            },
                        ),
                        add(
                            "lesson",
                            "lesson",
                            h.lesson,
                            "update",
                            when=h.when + timedelta(days=1),
                            before={"topic": None},
                            after={"topic": "Тема"},
                        ),
                        add(
                            "snapshot",
                            "grade",
                            uuid4(),
                            "update",
                            actor=h.other_teacher,
                            when=h.when + timedelta(days=1),
                            before={
                                "value": "4",
                                "offering_id": str(h.offering),
                                "group_id": h.group,
                                "student_id": str(h.student),
                            },
                            after={
                                "value": "5",
                                "offering_id": str(h.offering),
                                "group_id": h.group,
                                "student_id": str(h.student),
                            },
                        ),
                        add(
                            "old_group",
                            "grade",
                            uuid4(),
                            "created",
                            actor=h.other_teacher,
                            when=h.when + timedelta(days=1),
                            after={
                                "value": "5",
                                "offering_id": str(h.offering),
                                "group_id": h.other_group,
                                "student_id": str(h.other_student),
                            },
                        ),
                        add(
                            "foreign",
                            "grade",
                            uuid4(),
                            "created",
                            after={"offering_id": str(h.foreign), "group_id": h.other_group},
                        ),
                        add(
                            "statement",
                            "statement",
                            uuid4(),
                            "create",
                            after={"offering_id": str(h.offering)},
                        ),
                    ]
                )
            monkeypatch.setattr(app.state, "db_sessions", h.sessions, raising=False)
            monkeypatch.setattr(app.state, "access_client", AccessClient(h.provider), raising=False)
            monkeypatch.setitem(
                app.dependency_overrides,
                get_current_user,
                lambda: User(str(h.teacher), "teacher", ("teacher",)),
            )
            try:
                yield h
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


def expected_ids(h, labels):
    """Упорядочить выбранные исходные записи по публичному правилу страницы."""
    return [
        str(record.id)
        for record in sorted(
            (h.records[label] for label in labels),
            key=lambda record: (record.created_at, record.id.int),
            reverse=True,
        )
    ]


async def test_history_preserves_legacy_snapshots_soft_deletes_and_contract(client, history_data):
    """Прочитать удалённые сущности и автономные снимки, не меняя аудит и outbox."""
    h = history_data
    async with h.sessions() as session:
        before = await session.scalar(select(func.count()).select_from(AuditRecord))
        outgoing = await session.scalar(select(func.count()).select_from(TandemOutbox))
    response = await client.get(h.path)
    assert response.status_code == 200, response.text
    data = response.json()
    assert [row["id"] for row in data] == expected_ids(
        h, ["created", "updated", "deleted", "attendance", "lesson", "snapshot", "old_group"]
    )
    by_id = {row["id"]: row for row in data}
    assert by_id[str(h.records["created"].id)]["action"] == "create"
    assert by_id[str(h.records["updated"].id)]["action"] == "update"
    assert by_id[str(h.records["deleted"].id)]["action"] == "delete"
    assert by_id[str(h.records["snapshot"].id)]["before"]["value"] == "4"
    schema = {
        "type": "array",
        "items": {"$ref": "#/components/schemas/AuditRecord"},
        "components": CONTRACT["components"],
    }
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
    async with h.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AuditRecord)) == before
        assert await session.scalar(select(func.count()).select_from(TandemOutbox)) == outgoing


@pytest.mark.parametrize(
    "filters,labels",
    [
        ({"entity": "attendance"}, ["attendance"]),
        ({"entity": "lesson"}, ["lesson"]),
        ({"action": "delete"}, ["deleted"]),
        ({"action": "update"}, ["updated", "lesson", "snapshot"]),
        ({"date_from": "2026-12-01", "date_to": "2026-12-01"}, ["created", "updated", "deleted"]),
        (
            {"date_from": "2026-12-02", "date_to": "2026-12-02"},
            ["attendance", "lesson", "snapshot", "old_group"],
        ),
    ],
)
async def test_sql_filters_precede_pagination(client, history_data, filters, labels):
    """Применить фильтры к полной SQL-выборке, сохранив порядок записей."""
    h = history_data
    response = await client.get(h.path, params=filters)
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == expected_ids(h, labels)


async def test_student_actor_and_combined_filters(client, history_data):
    """Найти студента и автора также в старом аудите без контекста JSON."""
    h = history_data
    for filters, labels in [
        ({"student_id": str(h.student)}, ["created", "updated", "deleted", "attendance", "snapshot"]),
        ({"actor_id": str(h.other_teacher)}, ["snapshot", "old_group"]),
        (
            {
                "student_id": str(h.student),
                "actor_id": str(h.other_teacher),
                "entity": "grade",
                "action": "update",
            },
            ["snapshot"],
        ),
        ({"student_id": str(uuid4())}, []),
    ]:
        response = await client.get(h.path, params=filters)
        assert response.status_code == 200
        assert [row["id"] for row in response.json()] == expected_ids(h, labels)


@pytest.mark.parametrize(
    "role,status,count",
    [
        ("teacher", 200, 7),
        ("curator", 200, 6),
        ("methodist", 200, 7),
        ("admin", 200, 7),
        ("student", 403, 0),
        ("parent", 403, 0),
        ("guest", 403, 0),
    ],
)
async def test_history_role_matrix(client, history_data, monkeypatch, role, status, count):
    """Ограничить историю преподавателя и куратора, запретить студента и родителя."""
    h = history_data
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: User(str(h.teacher), "reader", (role,), schedule_group_ids=(h.group,)),
    )
    response = await client.get(h.path)
    assert response.status_code == status
    if status == 200:
        assert len(response.json()) == count
        if role == "curator":
            assert str(h.records["old_group"].id) not in {row["id"] for row in response.json()}


@pytest.mark.parametrize("allow_historical", [False, True])
async def test_curator_checks_historical_group_permission_before_pagination(
    client, history_data, monkeypatch, allow_historical
):
    """Ограничить выдачу группами, на которые сервис прав дал отдельное разрешение."""
    h = history_data
    curator_id = str(uuid4())
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: User(curator_id, "curator", ("curator",), schedule_group_ids=(h.group, h.other_group)),
    )

    async def decide(_user_id, resource, resource_id, _action):
        return allow_historical if resource == "group" and resource_id == h.other_group else True

    h.provider.has_access.side_effect = decide
    response = await client.get(h.path, params={"student_id": str(h.other_student), "limit": 1})
    assert response.status_code == 200
    expected = [str(h.records["old_group"].id)] if allow_historical else []
    assert [row["id"] for row in response.json()] == expected
    assert "X-Next-Cursor" not in response.headers
    h.provider.has_access.assert_any_await(curator_id, "group", h.other_group, "read")


async def test_ownership_group_denial_and_dependency_failure(client, history_data, monkeypatch):
    """Не разрешать чужую дисциплину по дополнительной студенческой роли или отказу access."""
    h = history_data
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: User(str(h.other_teacher), "mixed", ("teacher", "student"), schedule_group_ids=(h.group,)),
    )
    assert (await client.get(h.path)).status_code == 403
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(h.teacher), "owner", ("teacher",))
    )
    assert (await client.get(f"/api/v1/journal/offerings/{h.foreign}/history")).status_code == 403
    h.provider.has_access.side_effect = [True, False]
    assert (await client.get(h.path)).status_code == 403
    app.state.access_client = AccessClient()
    assert (await client.get(h.path)).status_code == 503


async def test_cursor_handles_ties_and_filter_binding(client, history_data):
    """Пройти все страницы без повторов и отклонить курсор с другими фильтрами."""
    h = history_data
    found, cursor = [], None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        response = await client.get(h.path, params=params)
        assert response.status_code == 200, response.text
        found.extend(row["id"] for row in response.json())
        next_cursor = response.headers.get("X-Next-Cursor")
        if next_cursor is None:
            break
        cursor = next_cursor
        assert len(found) <= 7
    assert found == expected_ids(
        h, ["created", "updated", "deleted", "attendance", "lesson", "snapshot", "old_group"]
    )
    response = await client.get(h.path, params={"cursor": cursor, "entity": "grade"})
    assert response.status_code == 400 and response.json()["code"] == "invalid_cursor"


@pytest.mark.parametrize(
    "filters",
    [
        {"limit": 0},
        {"limit": 201},
        {"cursor": "!"},
        {"entity": "statement"},
        {"actor_id": "invalid"},
        {"date_from": "2026-12-09", "date_to": "2026-12-08"},
        {"unexpected": "value"},
    ],
)
async def test_invalid_filters_are_problems(client, history_data, filters):
    """Вернуть контролируемую ошибку вместо неограниченной или неверной выборки."""
    response = await client.get(history_data.path, params=filters)
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"


async def test_missing_offering_and_missing_authentication(client, history_data, monkeypatch):
    """Вернуть 404 для отсутствующей дисциплины и 401 без аутентификации."""
    assert (await client.get(f"/api/v1/journal/offerings/{uuid4()}/history")).status_code == 404
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    assert (await client.get(history_data.path)).status_code == 401
