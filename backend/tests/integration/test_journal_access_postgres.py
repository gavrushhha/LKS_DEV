"""Ресурсная авторизация HTTP-запросов с PostgreSQL и Redis."""

import os
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubPolicy
from app.main import app
from app.models.journal import (
    Attendance,
    AttendanceBulkRequestRecord,
    AuditRecord,
    Grade,
    JournalStudent,
    Lesson,
    Offering,
)
from app.models.schedule_dictionary import ScheduleGroup

pytestmark = pytest.mark.integration


@pytest.fixture
async def resource_journal(monkeypatch):
    """Создать собственные записи в отдельной тестовой БД и удалить их после проверки."""
    dsn = os.getenv("LKS_T101_TEST_DSN", "")
    redis_url = os.getenv("LKS_T101_REDIS_URL", "")
    if not dsn or not redis_url:
        pytest.skip("Укажите LKS_T101_TEST_DSN и LKS_T101_REDIS_URL тестового контура")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL с именем *_test")
    monkeypatch.setattr(settings, "app_env", "dev")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(redis_url, decode_responses=True)
    teacher, foreign_teacher, student, other_student, offering, foreign, lesson = [uuid4() for _ in range(7)]
    group, foreign_group = [str(uuid4().int % 10**15 + 1) for _ in range(2)]
    async with sessions.begin() as session:
        session.add_all([ScheduleGroup(source_id=group), ScheduleGroup(source_id=foreign_group)])
        await session.flush()
        session.add_all(
            [
                Offering(
                    id=offering,
                    curriculum_unit_id=uuid4(),
                    teacher_id=teacher,
                    group_id=group,
                    period_id=uuid4(),
                ),
                Offering(
                    id=foreign,
                    curriculum_unit_id=uuid4(),
                    teacher_id=foreign_teacher,
                    group_id=foreign_group,
                    period_id=uuid4(),
                ),
                JournalStudent(id=student, name="Студент", group_id=group),
                JournalStudent(id=other_student, name="Другой студент", group_id=group),
            ]
        )
        await session.flush()
        session.add(
            Lesson(
                id=lesson,
                offering_id=offering,
                date=date.today(),
                pair_number=1,
                lesson_type="practice",
                extra=True,
            )
        )
        now = datetime.now(UTC)
        session.add_all(
            [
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
                for identifier in (student, other_student)
            ]
        )
    users = {
        "teacher": teacher,
        "student": student,
        "parent": uuid4(),
        "curator": uuid4(),
        "methodist": uuid4(),
        "admin": uuid4(),
    }
    policy = StubPolicy.model_validate(
        {
            "principals": [
                {
                    "id": str(identifier),
                    "login": role,
                    "roles": [role],
                    "group_ids": [group],
                    "child_ids": [str(student)] if role == "parent" else [],
                    "child_group_ids": [group] if role == "parent" else [],
                }
                for role, identifier in users.items()
            ],
            "token_hashes": {
                sha256(f"test-{role}".encode()).hexdigest(): str(identifier)
                for role, identifier in users.items()
            },
            "grants": [
                {
                    "user_id": str(identifier),
                    "resource": resource,
                    "resource_id": "*",
                    "actions": ["read", "write"],
                }
                for identifier in users.values()
                for resource in ("offering", "group")
            ],
        }
    )
    stub = StubAccessProvider(policy)
    app.state.db_sessions = sessions
    app.state.access_stub = stub
    app.state.access_client = AccessClient(stub, redis, namespace=f"test:{stub.namespace}")
    try:
        yield sessions, redis, policy, offering, foreign, lesson, student, users
    finally:
        async with sessions.begin() as session:
            marks = select(Attendance.id).where(Attendance.lesson_id == lesson)
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(marks)))
            await session.execute(
                delete(AttendanceBulkRequestRecord).where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            await session.execute(delete(Attendance).where(Attendance.lesson_id == lesson))
            await session.execute(delete(Grade).where(Grade.offering_id == offering))
            await session.execute(delete(Lesson).where(Lesson.id == lesson))
            await session.execute(delete(Offering).where(Offering.id.in_([offering, foreign])))
            await session.execute(
                delete(JournalStudent).where(JournalStudent.id.in_([student, other_student]))
            )
            await session.execute(
                delete(ScheduleGroup).where(ScheduleGroup.source_id.in_([group, foreign_group]))
            )
        await redis.aclose()
        await engine.dispose()


@pytest.mark.parametrize("role", ["teacher", "student", "parent", "curator", "methodist", "admin"])
async def test_role_matrix_on_real_http_and_sql(client, resource_journal, role):
    """Проверить чтение оценок, чужую дисциплину и запись посещаемости для каждой роли."""
    _, _, _, offering, foreign, lesson, student, _ = resource_journal
    headers = {"Authorization": f"Bearer test-{role}"}
    response = await client.get(f"/api/v1/journal/offerings/{offering}/grades", headers=headers)
    assert response.status_code == 200
    assert len(response.json()) == (1 if role in {"student", "parent"} else 2)
    response = await client.get(f"/api/v1/journal/offerings/{foreign}/lessons", headers=headers)
    assert response.status_code == (200 if role in {"methodist", "admin"} else 403)
    response = await client.post(
        f"/api/v1/journal/offerings/{offering}/attendance:bulk",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"lesson_id": str(lesson), "items": [{"student_id": str(student)}]},
    )
    assert response.status_code == (200 if role in {"teacher", "methodist", "admin"} else 403)


async def test_changed_policy_blocks_idempotent_replay_without_writes(client, resource_journal):
    """Не выдавать прежний результат записи после отзыва права на группу."""
    sessions, redis, policy, offering, _, lesson, student, users = resource_journal
    headers = {"Authorization": "Bearer test-teacher", "Idempotency-Key": str(uuid4())}
    body = {"lesson_id": str(lesson), "items": [{"student_id": str(student), "status": "present"}]}
    path = f"/api/v1/journal/offerings/{offering}/attendance:bulk"
    assert (await client.post(path, headers=headers, json=body)).status_code == 200
    namespace = app.state.access_client._namespace
    keys = []
    async for key in redis.scan_iter(match="access:decision:v1:*"):
        keys.append(key)
    ttls = [await redis.ttl(key) for key in keys]
    assert keys and all(0 < ttl <= 60 for ttl in ttls)
    revoked = policy.model_copy(
        update={
            "grants": tuple(
                g for g in policy.grants if not (g.user_id == users["teacher"] and g.resource == "group")
            )
        }
    )
    stub = StubAccessProvider(revoked)
    app.state.access_client = AccessClient(stub, redis, namespace=f"test:{stub.namespace}")
    assert app.state.access_client._namespace != namespace
    assert (await client.post(path, headers=headers, json=body)).status_code == 403
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Attendance).where(Attendance.lesson_id == lesson)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AttendanceBulkRequestRecord)
                .where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            == 1
        )


@pytest.mark.parametrize("operation", ["create_lesson", "patch_grade", "delete_grade", "bulk_grades"])
async def test_denied_group_blocks_every_other_writer(client, resource_journal, operation):
    """Отклонить запись каждого вида без разрешения на группу и без побочных изменений."""
    sessions, redis, policy, offering, _, _, student, users = resource_journal
    headers = {"Authorization": "Bearer test-teacher"}
    path = f"/api/v1/journal/offerings/{offering}"
    grades = (await client.get(path + "/grades", headers=headers)).json()
    grade = grades[0]
    revoked = policy.model_copy(
        update={
            "grants": tuple(
                grant
                for grant in policy.grants
                if not (grant.user_id == users["teacher"] and grant.resource == "group")
            )
        }
    )
    stub = StubAccessProvider(revoked)
    app.state.access_client = AccessClient(stub, redis, namespace=f"test:{stub.namespace}")
    if operation == "create_lesson":
        response = await client.post(
            path + "/lessons",
            headers=headers,
            json={
                "date": date.today().isoformat(),
                "pair_number": 2,
                "lesson_type": "practice",
                "comment": "Дополнительное занятие",
            },
        )
    elif operation == "bulk_grades":
        response = await client.post(
            path + "/grades:bulk",
            headers=headers,
            json={"items": [{"student_id": str(student), "value": "4", "grade_type": "exam"}]},
        )
    elif operation == "patch_grade":
        response = await client.patch(
            f"/api/v1/journal/grades/{grade['id']}",
            headers={**headers, "If-Match": grade["etag"]},
            json={"value": "4", "comment": "Проверка отказа в изменении"},
        )
    else:
        response = await client.delete(
            f"/api/v1/journal/grades/{grade['id']}",
            headers=headers,
            params={"reason": "Проверка отказа в удалении"},
        )
    assert response.status_code == 403, response.text
    async with sessions() as session:
        rows = (await session.scalars(select(Grade).where(Grade.offering_id == offering))).all()
        assert len(rows) == 2 and all(row.value == "5" and row.deleted_at is None for row in rows)
        assert (
            await session.scalar(
                select(func.count()).select_from(Lesson).where(Lesson.offering_id == offering)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.actor_id == users["teacher"])
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AttendanceBulkRequestRecord)
                .where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            == 0
        )
