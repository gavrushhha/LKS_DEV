"""Реальные транзакции, API и гонки посещаемости на отдельной PostgreSQL."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app
from app.models.journal import (
    Attendance,
    AttendanceBulkRequestRecord,
    AuditRecord,
    BulkRequestRecord,
    Lesson,
    Offering,
    Statement,
)
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.attendance_repository import AttendanceRepository
from app.schemas.attendance import AttendanceBulkRequest
from app.services.attendance_service import AttendanceService

pytestmark = pytest.mark.integration


@pytest.fixture
async def stand(monkeypatch):
    """Подготовить только собственные синтетические записи и удалить их после проверки."""
    dsn = os.environ.get("LKS_T91_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T91_TEST_DSN отдельной PostgreSQL с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL БД с именем *_test")
    access = AsyncMock(spec=AccessClient)
    access.has_access.return_value = True
    monkeypatch.setattr(app.state, "access_client", access, raising=False)
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    offering, lesson, teacher, period = uuid4(), uuid4(), uuid4(), uuid4()
    group = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
    user = User(str(teacher), "test_teacher", ("teacher",))
    async with sessions.begin() as s:
        s.add(ScheduleGroup(source_id=group, title="Тест Т9.1"))
        await s.flush()
        s.add(
            Offering(
                id=offering, curriculum_unit_id=uuid4(), teacher_id=teacher, group_id=group, period_id=period
            )
        )
        await s.flush()
        s.add(
            Lesson(
                id=lesson,
                offering_id=offering,
                date=date.today(),
                pair_number=1,
                lesson_type="practice",
                extra=True,
            )
        )

    async def apply(items, key=None, actor=user, lesson_id=lesson):
        async with sessions() as s:
            return await AttendanceService(AttendanceRepository(s), access).bulk_upsert(
                offering, actor, key or uuid4(), AttendanceBulkRequest(lesson_id=lesson_id, items=items)
            )

    try:
        yield sessions, offering, lesson, user, period, apply
    finally:
        async with sessions.begin() as s:
            ids = select(Attendance.id).where(Attendance.lesson_id == lesson)
            await s.execute(
                delete(AuditRecord).where(AuditRecord.entity == "attendance", AuditRecord.entity_id.in_(ids))
            )
            await s.execute(delete(Attendance).where(Attendance.lesson_id == lesson))
            await s.execute(
                delete(AttendanceBulkRequestRecord).where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            await s.execute(delete(BulkRequestRecord).where(BulkRequestRecord.offering_id == offering))
            await s.execute(delete(Statement).where(Statement.offering_id == offering))
            await s.execute(delete(Lesson).where(Lesson.id == lesson))
            await s.execute(delete(Offering).where(Offering.id == offering))
            await s.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == group))
        await engine.dispose()


async def test_upsert_defaults_partial_errors_audit_and_replay(stand):
    """Создать пять статусов, обновить без дубля и повторить запрос без нового аудита."""
    sessions, offering, lesson, user, period, apply = stand
    students = [uuid4() for _ in range(6)]
    result = await apply(
        [
            {"student_id": str(s), "status": status}
            for s, status in zip(students, ["present", "absent", "late", "excused", "sick"], strict=False)
        ]
        + [
            {"student_id": str(students[5])},
            {"student_id": "invalid"},
            {"student_id": str(uuid4()), "status": None},
        ]
    )
    assert (result.created, result.applied) == (6, 6)
    assert [e.index for e in result.errors] == [6, 7]
    key = uuid4()
    request = [{"student_id": str(students[0]), "status": "sick"}]
    changed = await apply(request, key)
    assert changed.updated == 1
    assert (await apply(request, key)) == changed
    assert (await apply(request)).skipped == 1
    async with sessions() as s:
        marks = list(await s.scalars(select(Attendance).where(Attendance.lesson_id == lesson)))
        assert len(marks) == 6
        assert next(a for a in marks if a.student_id == students[5]).status == "absent"
        audit = list(
            await s.scalars(select(AuditRecord).where(AuditRecord.entity_id.in_([a.id for a in marks])))
        )
        assert len(audit) == 7
        update = next(a for a in audit if a.action == "updated")
        assert update.before == {"status": "present"}
        assert update.after["status"] == "sick"
        assert update.actor_id == UUID(user.id)
    with pytest.raises(ApiError, match="Ключ уже использован"):
        await apply([{"student_id": str(students[0]), "status": "late"}], key)


async def test_concurrent_replays_and_distinct_keys_do_not_duplicate(stand):
    """Выполнить запросы через независимые соединения PostgreSQL."""
    sessions, _, lesson, _, _, apply = stand
    student, key = uuid4(), uuid4()
    body = [{"student_id": str(student), "status": "present"}]
    a, b = await asyncio.gather(apply(body, key), apply(body, key))
    assert a == b and a.created == 1
    c, d = await asyncio.gather(apply(body), apply(body))
    assert c.skipped == d.skipped == 1
    async with sessions() as s:
        assert (
            await s.scalar(select(func.count()).select_from(Attendance).where(Attendance.lesson_id == lesson))
            == 1
        )
        mark = await s.scalar(select(Attendance.id).where(Attendance.lesson_id == lesson))
        assert (
            await s.scalar(select(func.count()).select_from(AuditRecord).where(AuditRecord.entity_id == mark))
            == 1
        )


async def test_scope_closed_statement_and_missing_lesson(stand):
    """Отвергнуть чужого преподавателя, неверное занятие и закрытую ведомость."""
    sessions, offering, lesson, user, period, apply = stand
    body = [{"student_id": str(uuid4())}]
    with pytest.raises(ApiError) as denied:
        await apply(body, actor=User(str(uuid4()), "foreign", ("teacher",)))
    assert denied.value.status_code == 403
    with pytest.raises(ApiError) as missing:
        await apply(body, lesson_id=uuid4())
    assert missing.value.status_code == 404
    async with sessions.begin() as s:
        s.add(
            Statement(id=uuid4(), offering_id=offering, period_id=period, version=1, status="closed", rows=[])
        )
    with pytest.raises(ApiError) as closed:
        await apply(body)
    assert closed.value.code == "statement_closed"


async def test_key_expiry_and_operation_namespaces(stand):
    """Разделить ключи оценок и посещаемости и разрешить новое тело после истечения TTL."""
    sessions, offering, lesson, user, _, apply = stand
    key, student = uuid4(), uuid4()
    async with sessions.begin() as s:
        s.add(
            BulkRequestRecord(
                key=key,
                actor_id=UUID(user.id),
                offering_id=offering,
                request_hash="0" * 64,
                result={"created": 10},
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        )
    assert (await apply([{"student_id": str(student)}], key)).created == 1
    async with sessions.begin() as s:
        rec = await s.scalar(
            select(AttendanceBulkRequestRecord).where(
                AttendanceBulkRequestRecord.key == key,
                AttendanceBulkRequestRecord.offering_id == offering,
            )
        )
        rec.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (await apply([{"student_id": str(student), "status": "late"}], key)).updated == 1


async def test_api_roundtrip_and_boundary(stand):
    """Проверить настоящий маршрут, сервис и SQL с заменой только доверенной идентичности."""
    sessions, offering, lesson, user, _, _ = stand
    previous_sessions = getattr(app.state, "db_sessions", None)
    app.state.db_sessions = sessions
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/v1/journal/offerings/{offering}/attendance:bulk"
            body = {"lesson_id": str(lesson), "items": [{"student_id": str(uuid4())} for _ in range(200)]}
            headers = {"Idempotency-Key": str(uuid4())}
            response = await client.post(path, json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["created"] == 200
            assert (await client.post(path, json=body, headers=headers)).json() == response.json()
            body["items"].append({"student_id": str(uuid4())})
            assert (await client.post(path, json=body, headers=headers)).status_code == 400
            assert (await client.post(path, json={"lesson_id": str(lesson), "items": []})).status_code == 400
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        if previous_sessions is None:
            del app.state.db_sessions
        else:
            app.state.db_sessions = previous_sessions


async def test_failure_rolls_back_marks_audit_and_reservation(stand, monkeypatch):
    """Откатить данные и ключ при сбое после подготовки отметок."""
    sessions, offering, lesson, _, _, apply = stand
    async with sessions() as session:

        async def fail():
            raise RuntimeError("synthetic flush failure")

        monkeypatch.setattr(session, "flush", fail)
        with pytest.raises(RuntimeError, match="synthetic"):
            await AttendanceService(AttendanceRepository(session), app.state.access_client).bulk_upsert(
                offering,
                stand[3],
                uuid4(),
                AttendanceBulkRequest(
                    lesson_id=lesson, items=[{"student_id": str(uuid4()), "status": "present"}]
                ),
            )
    async with sessions() as s:
        assert (
            await s.scalar(select(func.count()).select_from(Attendance).where(Attendance.lesson_id == lesson))
            == 0
        )
        assert (
            await s.scalar(
                select(func.count())
                .select_from(AttendanceBulkRequestRecord)
                .where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            == 0
        )


async def test_duplicates_empty_batch_and_soft_deleted_history(stand):
    """Сохранить порядок строк, не трогать отсутствующих студентов и историю удаления."""
    sessions, _, lesson, _, _, apply = stand
    student, untouched = uuid4(), uuid4()
    result = await apply(
        [
            {"student_id": str(student)},
            {"student_id": str(student), "status": "present"},
            {"student_id": str(student), "status": "present"},
        ]
    )
    assert (result.created, result.updated, result.skipped) == (1, 1, 1)
    assert (await apply([])).applied == 0
    async with sessions.begin() as s:
        mark = await s.scalar(select(Attendance).where(Attendance.lesson_id == lesson))
        assert mark.student_id == student and mark.status == "present"
        mark.deleted_at = datetime.now(UTC)
    assert (await apply([{"student_id": str(student), "status": "late"}])).created == 1
    async with sessions() as s:
        marks = list(await s.scalars(select(Attendance).where(Attendance.lesson_id == lesson)))
        assert len(marks) == 2 and sum(a.deleted_at is None for a in marks) == 1
        assert all(a.student_id != untouched for a in marks)


async def test_old_attendance_has_no_unrequested_grade_edit_window(stand):
    """Не переносить правило 30 дней для оценок на посещаемость без требования ТЗ."""
    sessions, _, lesson, _, _, apply = stand
    student = uuid4()
    await apply([{"student_id": str(student)}])
    async with sessions.begin() as s:
        row = await s.get(Lesson, lesson)
        row.date = date.today() - timedelta(days=31)
    assert (await apply([{"student_id": str(student), "status": "excused"}])).updated == 1


async def test_api_retains_valid_row_with_invalid_unicode(stand):
    """Повреждённая строка не должна отменять успешно валидированную отметку."""
    import json

    sessions, offering, lesson, user, _, _ = stand
    previous_sessions = getattr(app.state, "db_sessions", None)
    app.state.db_sessions = sessions
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        student = uuid4()
        data = {"lesson_id": str(lesson), "items": [{"student_id": "\ud800"}, {"student_id": str(student)}]}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/journal/offerings/{offering}/attendance:bulk",
                content=json.dumps(data),
                headers={"Idempotency-Key": str(uuid4()), "Content-Type": "application/json"},
            )
        assert response.status_code == 200, response.text
        assert response.json()["created"] == 1
        assert [error["index"] for error in response.json()["errors"]] == [0]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.state.db_sessions = previous_sessions


async def test_replay_still_returns_applied_result_after_statement_closes(stand):
    """Закрытие запрещает новые записи, но не чтение результата прежнего запроса."""
    sessions, offering, _, _, period, apply = stand
    key = uuid4()
    items = [{"student_id": str(uuid4()), "status": "present"}]
    applied = await apply(items, key)
    async with sessions.begin() as session:
        session.add(
            Statement(id=uuid4(), offering_id=offering, period_id=period, version=1, status="closed", rows=[])
        )
    assert await apply(items, key) == applied
    with pytest.raises(ApiError) as error:
        await apply(items)
    assert error.value.code == "statement_closed"
