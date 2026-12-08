"""Матрица ресурсных прав и сквозные HTTP-проверки журнала."""

from datetime import UTC, date, datetime
from hashlib import sha256
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubPolicy
from app.main import app
from app.models.base import Base
from app.models.journal import Grade, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.services.journal_access import JournalAccess, JournalResource


@pytest.mark.parametrize("role", ["student", "parent", "curator", "teacher", "methodist", "admin"])
@pytest.mark.parametrize("action", ["read", "write"])
async def test_role_matrix_never_replaces_resource_and_group_decisions(role, action):
    """Допустить чтение своей области и запись только разрешённым ролям."""
    actor, offering, child = uuid4(), uuid4(), uuid4()
    user = User(
        str(actor),
        "test",
        (role,),
        schedule_group_ids=("101",),
        schedule_child_ids=(str(child),),
        journal_child_group_ids=("101",),
    )
    resource = JournalResource(offering, actor, "101")
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    authorizer = JournalAccess(MagicMock(), AccessClient(provider))
    allowed = action == "read" or role in {"teacher", "methodist", "admin"}
    if allowed:
        await authorizer.require_resource(user, resource, action)
        assert provider.has_access.await_count == 2
    else:
        with pytest.raises(ApiError) as error:
            await authorizer.require_resource(user, resource, action)
        assert error.value.status_code == 403
        provider.has_access.assert_not_awaited()


@pytest.mark.parametrize("role", ["student", "parent", "curator", "teacher", "methodist", "admin"])
async def test_group_denial_blocks_every_role_even_when_offering_is_allowed(role):
    """Не заменять отказ по группе разрешением по дисциплине или ролью администратора."""
    actor = uuid4()
    user = User(
        str(actor),
        "test",
        (role,),
        schedule_group_ids=("101",),
        schedule_child_ids=(str(uuid4()),),
        journal_child_group_ids=("101",),
    )
    provider = AsyncMock(has_access=AsyncMock(side_effect=[True, False]))
    with pytest.raises(ApiError) as error:
        await JournalAccess(MagicMock(), AccessClient(provider)).require_resource(
            user, JournalResource(uuid4(), actor, "101"), "read"
        )
    assert error.value.status_code == 403


async def test_teacher_cannot_use_foreign_offering_even_with_broad_stub_permission():
    """Сохранить серверную проверку владельца дисциплины."""
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    with pytest.raises(ApiError) as error:
        await JournalAccess(MagicMock(), AccessClient(provider)).require_resource(
            User(str(uuid4()), "teacher", ("teacher",)), JournalResource(uuid4(), uuid4(), "101"), "write"
        )
    assert error.value.status_code == 403
    provider.has_access.assert_not_awaited()


@pytest.fixture
def journal_http(monkeypatch):
    """Подготовить реальные SQL-данные и заменить только асинхронный транспорт SQLite."""
    monkeypatch.setattr(settings, "dictionary_db_schema", "education")
    engine = create_engine("sqlite://").execution_options(schema_translate_map={"education": None})
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        teacher, student, other_student, offering, denied = [uuid4() for _ in range(5)]
        session.add(ScheduleGroup(source_id="101", title="Группа"))
        session.add_all(
            [
                JournalStudent(id=student, name="Первый студент", group_id="101"),
                JournalStudent(id=other_student, name="Второй студент", group_id="101"),
            ]
        )
        for identifier in (offering, denied):
            session.add(
                Offering(
                    id=identifier,
                    curriculum_unit_id=uuid4(),
                    teacher_id=teacher,
                    period_id=uuid4(),
                    group_id="101",
                )
            )
        session.flush()
        lesson = Lesson(
            id=uuid4(),
            offering_id=offering,
            date=date.today(),
            pair_number=1,
            lesson_type="practice",
            extra=True,
        )
        session.add(lesson)
        now = datetime.now(UTC)
        for identifier in (student, other_student):
            session.add(
                Grade(
                    id=uuid4(),
                    offering_id=offering,
                    student_id=identifier,
                    value="5",
                    grade_type="current",
                    weight=1,
                    created_by=teacher,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
        policy = StubPolicy.model_validate(
            {
                "principals": [
                    {"id": str(student), "login": "student", "roles": ["student"], "group_ids": ["101"]}
                ],
                "token_hashes": {sha256(b"test-student-token").hexdigest(): str(student)},
                "grants": [
                    {
                        "user_id": str(student),
                        "resource": "offering",
                        "resource_id": str(offering),
                        "actions": ["read"],
                    },
                    {"user_id": str(student), "resource": "group", "resource_id": "101", "actions": ["read"]},
                ],
            }
        )
        stub = StubAccessProvider(policy)
        app.state.access_stub = stub
        app.state.access_client = AccessClient(stub, namespace=stub.namespace)
        db = AsyncMock(spec=AsyncSession)
        db.in_transaction = MagicMock(return_value=True)
        db.execute.side_effect = session.execute
        db.scalars.side_effect = session.scalars
        db.get.side_effect = session.get
        monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
        yield offering, denied, student, other_student
    engine.dispose()


async def test_http_student_cannot_read_another_students_grades_or_forge_roles(client, journal_http):
    """Проверить полный путь от серверного токена через права до SQL-фильтра оценок."""
    offering, denied, student, other = journal_http
    headers = {"Authorization": "Bearer test-student-token", "X-Role": "admin"}
    response = await client.get(f"/api/v1/journal/offerings/{offering}/grades", headers=headers)
    assert response.status_code == 200
    assert [item["student"]["id"] for item in response.json()] == [str(student)]
    response = await client.get(
        f"/api/v1/journal/offerings/{offering}/grades", params={"student_id": str(other)}, headers=headers
    )
    assert response.status_code == 200 and response.json() == []
    response = await client.get(f"/api/v1/journal/offerings/{denied}/lessons", headers=headers)
    assert response.status_code == 403
    response = await client.get(
        f"/api/v1/journal/offerings/{offering}/lessons", headers={"Authorization": "Bearer forged-token"}
    )
    assert response.status_code == 401


async def test_offering_totals_and_pagination_exclude_denied_resources(client, journal_http):
    """Отфильтровать запрещённую дисциплину до подсчёта total и курсора."""
    offering, _, _, _ = journal_http
    response = await client.get(
        "/api/v1/journal/offerings",
        params={"limit": 1},
        headers={"Authorization": "Bearer test-student-token"},
    )
    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["items"]] == [str(offering)]
    assert body["meta"]["total"] == 1
    assert body["meta"]["next_cursor"] is None
