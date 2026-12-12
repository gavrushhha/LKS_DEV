"""Проверки SQL-изоляции сводки и связанных шкал на настоящей PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.access_deps import get_access_client
from app.core.summary_deps import get_summary_calculation
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubPolicy
from app.main import app
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_summary import JournalSummaryRepository
from app.schemas.common import Ref
from app.schemas.summary import StudentSummary
from app.services.journal_read_access import JournalReadAccess

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


class CaptureCalculation:
    """Проверочный провайдер без реализации предметной формулы БРС."""

    def __init__(self):
        """Создать журнал проверочных входов и дополнительных строк ответа."""
        self.inputs = []
        self.extra = []

    async def calculate(self, inputs):
        """Запомнить реальные разрешённые SQL-входы и вернуть тестовую проекцию."""
        self.inputs.append(inputs)
        return [
            StudentSummary(
                student=Ref(id=str(student.id), name=student.name),
                avg=None,
                brs_points=None,
                grades_count=0,
                absences=0,
                lates=0,
                risk=False,
                risk_status="known",
                risk_reasons=[],
                calculation_status="calculated",
                source_allowed=None,
                script_hash="scope-test",
                rule_revision="scope-test",
                rule_imported_at=datetime.now(UTC),
                risk_policy_version="scope-test",
                risk_below_admission=False,
                risk_absence_excess=False,
                risk_basis={
                    "numerator": 0,
                    "confirmed_denominator": 1,
                    "unknown_lessons": 0,
                    "unmarked_lessons": 0,
                    "revisions": ["scope-test"],
                    "provenance": ["synthetic"],
                },
            )
            for student in inputs.students
        ] + self.extra


@pytest.fixture
async def world(monkeypatch):
    """Подготовить синтетические связи, серверную identity и разрешения без внешних сервисов."""
    dsn = os.getenv("LKS_T53_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна отдельная PostgreSQL в LKS_T53_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL *_test")
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
                sessions = async_sessionmaker(
                    connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                )
                groups = [str(uuid4().int % 10**18) for _ in range(3)]
                a, b, c, d, t1, t2, parent, curator, methodist, admin = [uuid4() for _ in range(10)]
                offerings = [uuid4() for _ in range(4)]
                scales = [uuid4() for _ in range(5)]
                lesson_ids = [uuid4() for _ in offerings]
                student_ids = [a, b, c, d]
                now = datetime.now(UTC)
                async with sessions.begin() as session:
                    session.add_all(ScheduleGroup(source_id=g, title="Тестовая группа") for g in groups)
                    session.add_all(
                        GradingScale(id=s, name=f"Шкала {i}", values=["3", "4"]) for i, s in enumerate(scales)
                    )
                    session.add_all(
                        JournalStudent(id=s, name=f"Студент {i}", group_id=groups[g])
                        for i, (s, g) in enumerate([(a, 0), (b, 0), (c, 1), (d, 2)])
                    )
                    await session.flush()
                    session.add_all(
                        Offering(
                            id=o,
                            curriculum_unit_id=uuid4(),
                            teacher_id=t,
                            group_id=groups[g],
                            period_id=uuid4(),
                            grading_scale_id=scales[i],
                        )
                        for i, (o, t, g) in enumerate(
                            zip(offerings, [t1, t2, t1, t2], [0, 1, 2, 0], strict=True)
                        )
                    )
                    await session.flush()
                    session.add_all(
                        Lesson(
                            id=lesson,
                            offering_id=offering,
                            date=date.today(),
                            pair_number=1,
                            lesson_type="lecture",
                        )
                        for lesson, offering in zip(lesson_ids, offerings, strict=True)
                    )
                    await session.flush()
                    # Чужая строка в той же дисциплине не должна попасть даже во входы провайдера.
                    session.add_all(
                        Grade(
                            id=uuid4(),
                            offering_id=offerings[0],
                            lesson_id=lesson_ids[0],
                            student_id=s,
                            value="4",
                            grade_type="current",
                            created_by=t1,
                            created_at=now,
                            updated_at=now,
                        )
                        for s in [a, b, c]
                    )
                    session.add_all(
                        Attendance(id=uuid4(), lesson_id=lesson_ids[0], student_id=s, status="present")
                        for s in [a, b, c]
                    )
                principals = {
                    "student": {"id": a, "roles": ["student"], "group_ids": [groups[0]]},
                    "parent": {
                        "id": parent,
                        "roles": ["parent"],
                        "child_ids": [c],
                        "child_group_ids": [groups[1]],
                    },
                    "curator": {"id": curator, "roles": ["curator"], "group_ids": [groups[0]]},
                    "teacher": {"id": t1, "roles": ["teacher"]},
                    "methodist": {"id": methodist, "roles": ["methodist"]},
                    "admin": {"id": admin, "roles": ["admin"]},
                    "student_curator": {"id": a, "roles": ["student", "curator"], "group_ids": [groups[1]]},
                    "teacher_curator": {"id": t1, "roles": ["teacher", "curator"], "group_ids": [groups[1]]},
                    "student_parent": {"id": a, "roles": ["student", "parent"], "child_ids": [c]},
                }

                # В каждой политике один principal: один ID может проверяться в разных сочетаниях ролей.
                def policy_for(role, *, deny=None, updates=None):
                    """Подготовить явные разрешения для проверяемого серверного пользователя."""
                    principal = principals[role] | {"login": role} | (updates or {})
                    grants = [
                        {
                            "user_id": principal["id"],
                            "resource": kind,
                            "resource_id": str(identifier),
                            "actions": ["read"],
                        }
                        for kind, ids in [
                            ("offering", offerings),
                            ("group", groups),
                            ("grading_scale", scales),
                        ]
                        for identifier in ids
                        if deny != (kind, str(identifier))
                    ]
                    return StubAccessProvider(
                        StubPolicy.model_validate(
                            {
                                "principals": [principal],
                                "token_hashes": {sha256(b"scope-test").hexdigest(): principal["id"]},
                                "grants": grants,
                            }
                        )
                    )

                def authenticate(role, **kwargs):
                    """Подключить общую dev identity и access из одной серверной политики."""
                    provider = policy_for(role, **kwargs)
                    app.state.access_stub = provider
                    app.state.access_client = AccessClient(provider)

                monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
                calculation = CaptureCalculation()
                monkeypatch.setitem(app.dependency_overrides, get_summary_calculation, lambda: calculation)
                statements = []

                def record_statement(conn, cursor, statement, parameters, context, executemany):
                    """Запомнить запросы после подготовки данных для проверки порядка авторизации."""
                    statements.append(statement)

                event.listen(connection.sync_connection, "before_cursor_execute", record_statement)
                yield SimpleNamespace(
                    offerings=offerings,
                    scales=scales,
                    students=student_ids,
                    groups=groups,
                    authenticate=authenticate,
                    calculation=calculation,
                    sessions=sessions,
                    monkeypatch=monkeypatch,
                    statements=statements,
                )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


HEADERS = {"Authorization": "Bearer scope-test"}


@pytest.mark.parametrize(
    ("role", "offering_index", "visible", "whole_group"),
    [
        ("student", 0, [0], False),
        ("parent", 1, [2], False),
        ("curator", 0, [0, 1], True),
        ("teacher", 0, [0, 1], True),
        ("methodist", 0, [0, 1], True),
        ("admin", 0, [0, 1], True),
        ("student_curator", 0, [0], False),
        ("student_curator", 1, [2], True),
        ("teacher_curator", 1, [2], True),
        ("student_parent", 0, [0], False),
        ("student_parent", 1, [2], False),
    ],
)
async def test_summary_projects_before_calculation(client, world, role, offering_index, visible, whole_group):
    """Ограничить SQL-входы и выход сводки для одиночных и смешанных ролей."""
    world.authenticate(role)
    response = await client.get(
        f"/api/v1/journal/offerings/{world.offerings[offering_index]}/summary", headers=HEADERS
    )
    assert response.status_code == 200, response.text
    expected = {world.students[i] for i in visible}
    inputs = world.calculation.inputs[-1]
    assert {s.id for s in inputs.students} == expected
    assert {g.student_id for g in inputs.grades} <= expected
    assert {a.student_id for a in inputs.attendance} <= expected
    assert inputs.whole_group is whole_group
    assert {item["student"]["id"] for item in response.json()["students"]} == {str(s) for s in expected}


@pytest.mark.parametrize("role", ["student", "parent", "curator", "teacher"])
async def test_summary_foreign_offering_never_calls_provider(client, world, role):
    """Отклонить чужую дисциплину независимо от широкого ресурсного разрешения."""
    world.authenticate(role)
    foreign = 2 if role != "teacher" else 1
    response = await client.get(
        f"/api/v1/journal/offerings/{world.offerings[foreign]}/summary", headers=HEADERS
    )
    assert response.status_code == 403
    assert world.calculation.inputs == []
    assert not any("education.grade." in sql or "education.attendance." in sql for sql in world.statements)


async def test_summary_filters_and_provider_cannot_expand_projection(client, world):
    """Пересечь чужой student_id и отфильтровать чужую строку ответа провайдера."""
    world.authenticate("student")
    world.calculation.extra = [
        StudentSummary(
            student=Ref(id=str(world.students[1]), name="Чужое имя"),
            avg=None,
            brs_points=None,
            grades_count=0,
            absences=0,
            lates=0,
            risk=False,
            risk_status="known",
            risk_reasons=[],
            calculation_status="calculated",
            source_allowed=None,
            script_hash="scope-test",
            rule_revision="scope-test",
            rule_imported_at=datetime.now(UTC),
            risk_policy_version="scope-test",
            risk_below_admission=False,
            risk_absence_excess=False,
            risk_basis={
                "numerator": 0,
                "confirmed_denominator": 1,
                "unknown_lessons": 0,
                "unmarked_lessons": 0,
                "revisions": ["scope-test"],
                "provenance": ["synthetic"],
            },
        )
    ]
    path = f"/api/v1/journal/offerings/{world.offerings[0]}/summary"
    response = await client.get(
        path, headers=HEADERS, params={"student_id": str(world.students[1]), "roles": "admin"}
    )
    assert response.status_code == 200 and response.json()["students"] == []
    inputs = world.calculation.inputs[-1]
    assert not inputs.students and not inputs.grades and not inputs.attendance


@pytest.mark.parametrize(
    ("role", "indexes"),
    [
        ("student", [0, 3]),
        ("parent", [1]),
        ("curator", [0, 3]),
        ("teacher", [0, 2]),
        ("methodist", [0, 1, 2, 3, 4]),
        ("admin", [0, 1, 2, 3, 4]),
        ("student_curator", [0, 1, 3]),
        ("teacher_curator", [0, 1, 2]),
        ("student_parent", [0, 1, 3]),
    ],
)
async def test_resource_scales_linked_scope(client, world, role, indexes):
    """Вернуть только связанные шкалы без дублей и без неиспользуемого шаблона для личных ролей."""
    world.authenticate(role)
    response = await client.get("/api/v1/grading-scales", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()} == {str(world.scales[i]) for i in indexes}
    assert len(response.json()) == len(indexes)


async def test_scale_filters_cannot_expose_foreign_template(client, world):
    """Не расширить область подменой UUID или клиентскими ролями."""
    world.authenticate("student")
    response = await client.get(
        "/api/v1/grading-scales", headers=HEADERS, params={"scale_id": str(world.scales[1]), "roles": "admin"}
    )
    assert response.status_code == 200 and response.json() == []
    response = await client.get(
        "/api/v1/grading-scales", headers=HEADERS, params={"offering_id": str(world.offerings[1])}
    )
    assert response.status_code == 403


@pytest.mark.parametrize("kind", ["offering", "group", "grading_scale"])
async def test_access_denial_is_not_replaced_by_local_link(client, world, kind):
    """Не заменить отказ access существующей учебной связью."""
    index = 0
    identifier = {
        "offering": world.offerings[index],
        "group": world.groups[index],
        "grading_scale": world.scales[index],
    }[kind]
    world.authenticate("student", deny=(kind, str(identifier)))
    response = await client.get(
        "/api/v1/grading-scales", headers=HEADERS, params={"scale_id": str(world.scales[0])}
    )
    assert response.status_code == 200 and response.json() == []
    if kind != "grading_scale":
        summary = await client.get(f"/api/v1/journal/offerings/{world.offerings[0]}/summary", headers=HEADERS)
        assert summary.status_code == 403


@pytest.mark.parametrize("path", ["/api/v1/grading-scales", "/api/v1/journal/offerings/{offering}/summary"])
async def test_authentication_and_unavailable_access(client, world, path, monkeypatch):
    """Не возвращать данные без токена либо при недоступном обязательном access."""
    world.authenticate("student")
    path = path.format(offering=world.offerings[0])
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers={"Authorization": "Bearer forged"})).status_code == 401
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: AccessClient())
    response = await client.get(path, headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "access_unavailable"


@pytest.mark.parametrize(("role", "updates"), [("parent", {"child_ids": []}), ("curator", {"group_ids": []})])
async def test_incomplete_context_does_not_give_global_list(client, world, role, updates):
    """Не заменять отсутствующую доверенную область общим каталогом."""
    world.authenticate(role, updates=updates)
    response = await client.get("/api/v1/grading-scales", headers=HEADERS)
    assert response.status_code == 403


async def test_parent_filter_cannot_select_another_child(client, world):
    """Не заменить доверенную связь родителя клиентским идентификатором студента."""
    world.authenticate("parent")
    response = await client.get(
        f"/api/v1/journal/offerings/{world.offerings[1]}/summary",
        headers=HEADERS,
        params={"student_id": str(world.students[0])},
    )
    assert response.status_code == 200 and response.json()["students"] == []
    assert not world.calculation.inputs[-1].students


async def test_privileged_scale_read_still_needs_access(client, world, monkeypatch):
    """Не превращать роль администратора в обход обязательного access на шкалу."""
    world.authenticate("admin", deny=("grading_scale", str(world.scales[4])))
    response = await client.get(
        "/api/v1/grading-scales", headers=HEADERS, params={"scale_id": str(world.scales[4])}
    )
    assert response.status_code == 200 and response.json() == []
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: AccessClient())
    response = await client.get("/api/v1/grading-scales", headers=HEADERS)
    assert response.status_code == 503


async def test_student_without_local_membership_does_not_read_group_templates(client, world):
    """Не заменить отсутствующее членство произвольным групповым контекстом студента."""
    world.authenticate("student", updates={"id": uuid4(), "group_ids": [world.groups[0]]})
    response = await client.get("/api/v1/grading-scales", headers=HEADERS)
    assert response.status_code == 200 and response.json() == []
    response = await client.get(f"/api/v1/journal/offerings/{world.offerings[0]}/summary", headers=HEADERS)
    assert response.status_code == 403


async def test_offering_group_change_cannot_reuse_previous_group_decision(world):
    """Не прочитать новую группу после переноса offering между авторизацией и SQL-чтением."""
    world.authenticate("teacher", deny=("group", world.groups[1]))
    user = app.state.access_stub.authenticate("scope-test")
    async with world.sessions() as session:
        access = JournalReadAccess(session, app.state.access_client)
        scope = await access.authorize(user, world.offerings[0])
        await session.execute(
            update(Offering).where(Offering.id == world.offerings[0]).values(group_id=world.groups[1])
        )
        inputs = await JournalSummaryRepository(session).read(scope, world.offerings[0])
        assert not inputs.students and not inputs.grades and not inputs.attendance and not inputs.lessons
        assert inputs.grading_scale is None and inputs.whole_group is False


async def test_unavailable_calculation_is_after_authorization(client, world, monkeypatch):
    """Отличить отсутствие конкретного снимка правил от неготовности всего обработчика."""
    world.authenticate("student")
    monkeypatch.delitem(app.dependency_overrides, get_summary_calculation)
    response = await client.get(f"/api/v1/journal/offerings/{world.offerings[0]}/summary", headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "brs_rules_unavailable"
