"""Реальные транзакции, API и гонки посещаемости на отдельной PostgreSQL."""

import asyncio
import json
import os
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app, lifespan, purge_expired_bulk_results
from app.models.grading_rules import GradingAttendanceBasis
from app.models.journal import (
    Attendance,
    AttendanceBulkRequestRecord,
    AuditRecord,
    BulkRequestRecord,
    JournalStudent,
    Lesson,
    Offering,
    Statement,
)
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.models.tandem_outbox import TandemOutbox
from app.repositories.attendance_repository import AttendanceRepository
from app.schemas.attendance import AttendanceBulkRequest
from app.services.attendance_service import AttendanceService

pytestmark = pytest.mark.integration


@pytest.fixture
async def journal_data():
    """Подготовить только собственные синтетические записи и удалить их после проверки."""
    dsn = os.environ.get("LKS_T91_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T91_TEST_DSN отдельной PostgreSQL с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL БД с именем *_test")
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

    try:
        yield sessions, offering, lesson, user, period
    finally:
        async with sessions.begin() as s:
            lesson_ids = select(Lesson.id).where(Lesson.offering_id == offering)
            ids = select(Attendance.id).where(Attendance.lesson_id.in_(lesson_ids))
            await s.execute(
                delete(AuditRecord).where(
                    AuditRecord.entity == "attendance_basis", AuditRecord.entity_id.in_(lesson_ids)
                )
            )
            await s.execute(
                delete(GradingAttendanceBasis).where(GradingAttendanceBasis.offering_id == offering)
            )
            await s.execute(
                delete(AuditRecord).where(AuditRecord.entity == "attendance", AuditRecord.entity_id.in_(ids))
            )
            await s.execute(
                delete(OutboxEvent).where(OutboxEvent.data["lesson_id"].as_string() == str(lesson))
            )
            await s.execute(delete(Attendance).where(Attendance.lesson_id.in_(lesson_ids)))
            await s.execute(
                delete(AttendanceBulkRequestRecord).where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            await s.execute(delete(BulkRequestRecord).where(BulkRequestRecord.offering_id == offering))
            await s.execute(delete(Statement).where(Statement.offering_id == offering))
            await s.execute(delete(Lesson).where(Lesson.offering_id == offering))
            await s.execute(delete(Offering).where(Offering.id == offering))
            await s.execute(delete(JournalStudent).where(JournalStudent.group_id == group))
            await s.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == group))
        await engine.dispose()


@pytest.fixture
def stand(journal_data, monkeypatch):
    sessions, offering, lesson, user, period = journal_data
    access = AsyncMock(spec=AccessClient)
    access.has_access.return_value = True
    monkeypatch.setattr(app.state, "access_client", access, raising=False)

    async def apply(items, key=None, actor=user, lesson_id=lesson):
        async with sessions() as s:
            return await AttendanceService(AttendanceRepository(s), access).bulk_upsert(
                offering, actor, key or uuid4(), AttendanceBulkRequest(lesson_id=lesson_id, items=items)
            )

    return sessions, offering, lesson, user, period, apply


async def _students(sessions, offering, count):
    ids = [uuid4() for _ in range(count)]
    async with sessions.begin() as session:
        group = (await session.get(Offering, offering)).group_id
        session.add_all(JournalStudent(id=i, name="Студент", group_id=group) for i in ids)
    return ids


async def _student(sessions, offering):
    return (await _students(sessions, offering, 1))[0]


async def test_upsert_defaults_partial_errors_audit_and_replay(stand):
    """Создать пять статусов, обновить без дубля и повторить запрос без нового аудита."""
    sessions, offering, lesson, user, period, apply = stand
    students = await _students(sessions, offering, 6)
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
        events = list(
            await s.scalars(
                select(OutboxEvent).where(OutboxEvent.data["lesson_id"].as_string() == str(lesson))
            )
        )
        assert len(events) == 7
        assert all(event.event_type == "attendance.marked" for event in events)
        update = next(a for a in audit if a.action == "updated")
        assert update.before["status"] == "present"
        assert update.before["lesson_id"] == str(lesson)
        assert update.before["offering_id"] == str(offering)
        assert update.after["status"] == "sick"
        assert update.actor_id == UUID(user.id)
    with pytest.raises(ApiError, match="Ключ уже использован"):
        await apply([{"student_id": str(students[0]), "status": "late"}], key)


async def test_concurrent_replays_and_distinct_keys_do_not_duplicate(stand):
    """Выполнить запросы через независимые соединения PostgreSQL."""
    sessions, offering, lesson, _, _, apply = stand
    student, key = await _student(sessions, offering), uuid4()
    body = [{"student_id": str(student), "status": "present"}]
    a, b = await asyncio.gather(apply(body, key), apply(body, key))
    assert a == b and a.created == 1
    c, d = await asyncio.gather(apply(body), apply(body))
    assert c.skipped == d.skipped == 1
    async with sessions() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.data["lesson_id"].as_string() == str(lesson))
            )
            == 1
        )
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
    key, student = uuid4(), await _student(sessions, offering)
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
            students = await _students(sessions, offering, 200)
            body = {"lesson_id": str(lesson), "items": [{"student_id": str(s)} for s in students]}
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
                    lesson_id=lesson,
                    items=[{"student_id": str(await _student(sessions, offering)), "status": "present"}],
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
    sessions, offering, lesson, _, _, apply = stand
    student, untouched = await _student(sessions, offering), uuid4()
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


async def test_existing_attendance_can_change_after_30_days_with_audit(stand):
    """Изменить давнюю отметку без потери истории и без требования особой роли."""
    sessions, offering, lesson, _, _, apply = stand
    student = await _student(sessions, offering)
    await apply([{"student_id": str(student)}])
    async with sessions.begin() as s:
        row = await s.get(Lesson, lesson)
        row.date = date.today() - timedelta(days=365)
    result = await apply([{"student_id": str(student), "status": "excused"}])
    assert result.updated == 1
    async with sessions() as s:
        mark = await s.scalar(select(Attendance).where(Attendance.lesson_id == lesson))
        assert mark.status == "excused"
        audits = list(await s.scalars(select(AuditRecord).where(AuditRecord.entity_id == mark.id)))
        assert len(audits) == 2


async def test_api_retains_valid_row_with_invalid_unicode(stand):
    """Повреждённая строка не должна отменять успешно валидированную отметку."""
    import json

    sessions, offering, lesson, user, _, _ = stand
    previous_sessions = getattr(app.state, "db_sessions", None)
    app.state.db_sessions = sessions
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        student = await _student(sessions, offering)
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


async def test_replay_checks_current_statement_state(stand):
    """Проверить актуальное состояние до ответа на повтор write-операции."""
    sessions, offering, _, _, period, apply = stand
    key = uuid4()
    items = [{"student_id": str(await _student(sessions, offering)), "status": "present"}]
    await apply(items, key)
    async with sessions.begin() as session:
        session.add(
            Statement(id=uuid4(), offering_id=offering, period_id=period, version=1, status="closed", rows=[])
        )
    with pytest.raises(ApiError) as error:
        await apply(items, key)
    assert error.value.code == "statement_closed"
    with pytest.raises(ApiError) as error:
        await apply(items)
    assert error.value.code == "statement_closed"


async def test_cached_teacher_cannot_write_after_offering_changes_owner(stand):
    """Проверить текущего владельца даже при наличии старой ORM-копии."""
    sessions, offering, lesson, user, _, _ = stand
    async with sessions() as session:
        cached = await session.get(Offering, offering)
        assert cached.teacher_id == UUID(user.id)
        await session.commit()
        async with sessions.begin() as editor:
            changed = await editor.get(Offering, offering)
            changed.teacher_id = uuid4()
        with pytest.raises(ApiError) as error:
            await AttendanceService(AttendanceRepository(session), app.state.access_client).bulk_upsert(
                offering,
                user,
                uuid4(),
                AttendanceBulkRequest(
                    lesson_id=lesson,
                    items=[{"student_id": str(uuid4())}],
                ),
            )
        assert (error.value.status_code, error.value.code) == (403, "insufficient_scope")


@pytest.mark.parametrize(
    "mode,status,code",
    [
        ("foreign_teacher", 403, "insufficient_scope"),
        ("access_denied", 403, "insufficient_scope"),
        ("access_unavailable", 503, "access_unavailable"),
        ("foreign_lesson", 404, "lesson_not_found"),
        ("missing_offering", 404, "offering_not_found"),
        ("student_role", 403, "insufficient_scope"),
    ],
)
@pytest.mark.parametrize("items_kind", ["valid", "empty", "invalid"])
async def test_api_access_failures_do_not_write_marks_audit_or_keys(
    stand, monkeypatch, mode, status, code, items_kind
):
    """Проверить запреты через HTTP и отсутствие побочных записей в PostgreSQL."""
    sessions, offering, lesson, user, period, _ = stand
    submitted_items = {
        "valid": [{"student_id": str(uuid4())}],
        "empty": [],
        "invalid": [{"student_id": "invalid"}],
    }[items_kind]
    target_offering, target_lesson, actor = offering, lesson, user
    other_offering = None
    if mode == "foreign_teacher":
        actor = User(str(uuid4()), "foreign", ("teacher",))
    elif mode == "student_role":
        actor = User(user.id, "student", ("student",))
    elif mode == "access_denied":
        app.state.access_client.has_access.return_value = False
    elif mode == "access_unavailable":
        app.state.access_client.has_access.side_effect = TimeoutError()
    elif mode == "missing_offering":
        target_offering = uuid4()
    elif mode == "foreign_lesson":
        other_offering, target_lesson = uuid4(), uuid4()
        async with sessions.begin() as session:
            original = await session.get(Offering, offering)
            session.add(
                Offering(
                    id=other_offering,
                    teacher_id=UUID(user.id),
                    group_id=original.group_id,
                    curriculum_unit_id=uuid4(),
                    period_id=period,
                )
            )
            await session.flush()
            session.add(
                Lesson(
                    id=target_lesson,
                    offering_id=other_offering,
                    date=date.today(),
                    pair_number=1,
                    lesson_type="practice",
                    extra=True,
                )
            )
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/journal/offerings/{target_offering}/attendance:bulk",
                json={
                    "lesson_id": str(target_lesson),
                    "items": submitted_items,
                    "teacher_id": user.id,
                    "roles": ["admin"],
                },
                headers={"Idempotency-Key": str(uuid4()), "X-Request-ID": "attendance-access-test"},
            )
        assert response.status_code == status, response.text
        assert response.json()["code"] == code
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["trace_id"] == response.headers["X-Request-ID"] == "attendance-access-test"
        async with sessions() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(Attendance)
                    .where(Attendance.lesson_id.in_([lesson, target_lesson]))
                )
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(AttendanceBulkRequestRecord)
                    .where(AttendanceBulkRequestRecord.offering_id.in_([offering, target_offering]))
                )
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(AuditRecord)
                    .where(AuditRecord.actor_id == UUID(actor.id))
                )
                == 0
            )
    finally:
        if other_offering:
            async with sessions.begin() as session:
                await session.execute(delete(Lesson).where(Lesson.id == target_lesson))
                await session.execute(delete(Offering).where(Offering.id == other_offering))


@pytest.mark.parametrize("roles", [("methodist",), ("admin",)])
async def test_api_privileged_roles_still_require_external_resource_access(stand, monkeypatch, roles):
    """Разрешить уполномоченную правку методиста и администратора через обычный маршрут."""
    sessions, offering, lesson, _, _, _ = stand
    actor = User(str(uuid4()), "privileged", roles)
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/journal/offerings/{offering}/attendance:bulk",
            json={
                "lesson_id": str(lesson),
                "items": [{"student_id": str(await _student(sessions, offering))}],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 1
    async with sessions() as session:
        group_id = await session.scalar(select(Offering.group_id).where(Offering.id == offering))
    assert {call.args for call in app.state.access_client.has_access.await_args_list} == {
        (actor.id, "offering", str(offering), "write"),
        (actor.id, "group", group_id, "write"),
    }


@pytest.mark.parametrize("revoke", ["resource", "owner"])
async def test_successful_key_does_not_bypass_revoked_access(stand, revoke):
    """Повтор не возвращает данные после отзыва ресурсных прав или смены владельца."""
    sessions, offering, lesson, user, _, apply = stand
    key = uuid4()
    body = [{"student_id": str(await _student(sessions, offering))}]
    assert (await apply(body, key)).created == 1
    if revoke == "resource":
        app.state.access_client.has_access.return_value = False
    else:
        async with sessions.begin() as session:
            row = await session.get(Offering, offering)
            row.teacher_id = uuid4()
    with pytest.raises(ApiError) as error:
        await apply(body, key)
    assert (error.value.status_code, error.value.code) == (403, "insufficient_scope")
    async with sessions() as session:
        mark = await session.scalar(select(Attendance.id).where(Attendance.lesson_id == lesson))
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity_id == mark)
            )
            == 1
        )


async def test_waiting_request_observes_new_teacher_after_lock_release(stand):
    """Отклонить старого преподавателя после изменения владельца ожидаемой строки."""
    sessions, offering, _, _, _, apply = stand

    async def attempt():
        try:
            return await apply([{"student_id": str(uuid4())}])
        except ApiError as error:
            return error

    async with asyncio.TaskGroup() as tasks:
        async with sessions.begin() as editor:
            row = await editor.scalar(select(Offering).where(Offering.id == offering).with_for_update())
            row.teacher_id = uuid4()
            await editor.flush()
            pending = tasks.create_task(attempt())
            async with asyncio.timeout(5):
                while not await editor.scalar(  # noqa: ASYNC110
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks AS waiting JOIN pg_locks AS held "
                        "USING (transactionid) WHERE NOT waiting.granted AND held.granted "
                        "AND held.pid = pg_backend_pid())"
                    )
                ):
                    await asyncio.sleep(0.01)
    error = pending.result()
    assert isinstance(error, ApiError)
    assert (error.status_code, error.code) == (403, "insufficient_scope")


@pytest.mark.parametrize(
    ("env", "access_url", "stub_enabled", "status", "code"),
    [
        ("dev", "", True, 200, None),
        ("dev", "", False, 503, "access_unavailable"),
        ("dev", "http://test", False, 503, "access_unavailable"),
        ("stage", "", False, 503, "authentication_unavailable"),
        ("prod", "", False, 503, "authentication_unavailable"),
    ],
)
async def test_http_attendance_with_application_dependencies(
    client, journal_data, monkeypatch, tmp_path, env, access_url, stub_enabled, status, code
):
    sessions, offering, lesson, _, _ = journal_data
    monkeypatch.setattr(settings, "app_env", env)
    monkeypatch.setattr(settings, "access_base_url", access_url)
    monkeypatch.setattr(settings, "access_stub_policy_file", "")
    if stub_enabled:
        policy = {
            "principals": [{"id": str(UUID(int=0)), "login": "test-methodist", "roles": ["methodist"]}],
            "token_hashes": {sha256(b"local").hexdigest(): str(UUID(int=0))},
            "grants": [
                {"user_id": str(UUID(int=0)), "resource": resource, "resource_id": "*", "actions": ["write"]}
                for resource in ("offering", "group")
            ],
        }
        policy_file = tmp_path / "access.json"
        policy_file.write_text(json.dumps(policy), encoding="utf-8")
        monkeypatch.setattr(settings, "access_stub_policy_file", str(policy_file))
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(os.environ["LKS_T91_TEST_DSN"]))
    student, key = await _student(sessions, offering), uuid4()
    async with lifespan(app):
        response = await client.post(
            f"/api/v1/journal/offerings/{offering}/attendance:bulk",
            headers={"Authorization": "Bearer local", "Idempotency-Key": str(key)},
            json={"lesson_id": str(lesson), "items": [{"student_id": str(student), "status": "present"}]},
        )
    assert response.status_code == status, response.text
    async with sessions() as session:
        mark = await session.scalar(select(Attendance).where(Attendance.lesson_id == lesson))
        record = await session.scalar(
            select(AttendanceBulkRequestRecord).where(AttendanceBulkRequestRecord.key == key)
        )
        audit = await session.scalar(
            select(AuditRecord).where(AuditRecord.after["student_id"].as_string() == str(student))
        )
        if status == 200:
            assert response.json()["created"] == 1
            assert (mark.student_id, mark.status) == (student, "present")
            assert audit.entity_id == mark.id
            assert audit.actor_id == record.actor_id == UUID(int=0)
        else:
            assert response.json()["code"] == code
            assert mark is None and record is None and audit is None


async def test_purge_expired_results_for_both_bulk_operations(journal_data):
    sessions, offering, _, user, _ = journal_data
    expired, active = uuid4(), uuid4()
    actor = UUID(user.id)
    models = (BulkRequestRecord, AttendanceBulkRequestRecord)
    async with sessions.begin() as session:
        for model in models:
            for key, hours in ((expired, -1), (active, 1)):
                session.add(
                    model(
                        key=key,
                        actor_id=actor,
                        offering_id=offering,
                        request_hash="0" * 64,
                        expires_at=datetime.now(UTC) + timedelta(hours=hours),
                        result={"created": 1},
                    )
                )
    await purge_expired_bulk_results(sessions)
    async with sessions() as session:
        for model in models:
            assert await session.get(model, (expired, actor, offering)) is None
            assert (await session.get(model, (active, actor, offering))).result == {"created": 1}


@pytest.fixture
async def attendance_http(stand, monkeypatch):
    from types import SimpleNamespace

    import app.repositories.attendance_repository as attendance_module
    import app.services.attendance_basis as basis_module
    from app.core.config import settings

    sessions, offering, lesson, user, period, _ = stand
    current = {"user": user, "time": datetime(2026, 12, 13, 12, tzinfo=UTC)}

    class Clock:
        @staticmethod
        def now(tz):
            return current["time"].astimezone(tz)

    monkeypatch.setattr(attendance_module, "datetime", Clock)
    monkeypatch.setattr(basis_module, "datetime", Clock)
    monkeypatch.setattr(settings, "journal_utc_offset_minutes", 180)
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: current["user"])
    async with sessions() as session:
        group = (await session.get(Offering, offering)).group_id
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(
            sessions=sessions,
            offering=offering,
            lesson=lesson,
            user=user,
            period=period,
            group=group,
            current=current,
            client=client,
            path=f"/api/v1/journal/offerings/{offering}/attendance:bulk",
            basis_path=f"/api/v1/journal/offerings/{offering}/attendance-basis",
        )


async def _attendance_counts(ctx):
    async with ctx.sessions() as session:
        return tuple(
            [
                await session.scalar(select(func.count()).select_from(model))
                for model in [
                    Attendance,
                    GradingAttendanceBasis,
                    AuditRecord,
                    AttendanceBulkRequestRecord,
                    TandemOutbox,
                ]
            ]
        )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    "age,role,reason,expected",
    [
        (30, "teacher", None, 200),
        (30, "methodist", None, 200),
        (30, "admin", None, 200),
        (31, "teacher", "Причина", 200),
        (31, "methodist", None, 200),
        (31, "methodist", "", 200),
        (31, "admin", "  ", 200),
        (31, "methodist", " а ", 200),
        (31, "admin", "Основание", 200),
        (30, "student", "Основание", 403),
        (30, "parent", None, 403),
        (30, "curator", None, 403),
    ],
)
async def test_attendance_age_does_not_block_initial_or_existing_http(
    attendance_http, existing, age, role, reason, expected
):
    ctx = attendance_http
    ctx.current["user"] = User(ctx.user.id, "test", (role,))
    student = await _student(ctx.sessions, ctx.offering)
    async with ctx.sessions.begin() as session:
        await session.execute(
            update(Lesson)
            .where(Lesson.id == ctx.lesson)
            .values(date=date(2026, 12, 13) - timedelta(days=age))
        )
        if existing:
            session.add(Attendance(id=uuid4(), lesson_id=ctx.lesson, student_id=student, status="absent"))
    before = await _attendance_counts(ctx)
    body = {"lesson_id": str(ctx.lesson), "items": [{"student_id": str(student), "status": "present"}]}
    if reason is not None:
        body["reason"] = reason
    response = await ctx.client.post(ctx.path, json=body, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == expected, response.text
    if expected != 200:
        assert await _attendance_counts(ctx) == before
    else:
        assert response.json()["applied"] == 1
        assert response.json()["updated" if existing else "created"] == 1
        async with ctx.sessions() as session:
            audit = await session.scalar(
                select(AuditRecord)
                .where(AuditRecord.entity == "attendance")
                .order_by(AuditRecord.created_at.desc())
            )
            if not (reason or "").strip():
                assert "reason" not in audit.after
            else:
                assert audit.after["reason"] == reason.strip()


async def test_attendance_replay_survives_local_day_change(attendance_http):
    ctx = attendance_http
    ctx.current["time"] = datetime(2026, 12, 13, 20, 59, tzinfo=UTC)
    async with ctx.sessions.begin() as session:
        await session.execute(update(Lesson).where(Lesson.id == ctx.lesson).values(date=date(2026, 11, 13)))
    body = {
        "lesson_id": str(ctx.lesson),
        "items": [{"student_id": str(await _student(ctx.sessions, ctx.offering)), "status": "present"}],
    }
    key = str(uuid4())
    first = await ctx.client.post(ctx.path, json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 200
    async with ctx.sessions() as session:
        record = await session.scalar(
            select(AttendanceBulkRequestRecord).where(AttendanceBulkRequestRecord.key == UUID(key))
        )
        expected_hash = sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        assert record.request_hash == expected_hash
    before = await _attendance_counts(ctx)
    ctx.current["time"] = datetime(2026, 12, 13, 21, 1, tzinfo=UTC)
    replay = await ctx.client.post(ctx.path, json=body, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json() == first.json()
    assert await _attendance_counts(ctx) == before
    ctx.current["user"] = User(ctx.user.id, "test", ("methodist",))
    assert (await ctx.client.post(ctx.path, json=body, headers={"Idempotency-Key": key})).status_code == 200
    changed_body = body | {"reason": "Основание"}
    assert (
        await ctx.client.post(ctx.path, json=changed_body, headers={"Idempotency-Key": key})
    ).status_code == 409
    assert await _attendance_counts(ctx) == before
    accepted = await ctx.client.post(ctx.path, json=changed_body, headers={"Idempotency-Key": str(uuid4())})
    assert accepted.status_code == 200 and accepted.json()["skipped"] == 1


@pytest.mark.parametrize("state", ["formed", "signed", "closed"])
async def test_late_attendance_does_not_bypass_access_or_statement(attendance_http, state):
    ctx = attendance_http
    ctx.current["user"] = User(ctx.user.id, "test", ("admin",))
    async with ctx.sessions.begin() as session:
        await session.execute(update(Lesson).where(Lesson.id == ctx.lesson).values(date=date(2026, 11, 12)))
        session.add(
            Statement(
                id=uuid4(), offering_id=ctx.offering, period_id=ctx.period, version=1, status=state, rows=[]
            )
        )
    before = await _attendance_counts(ctx)
    body = {"lesson_id": str(ctx.lesson), "items": [{"student_id": str(uuid4())}], "reason": "Основание"}
    blocked = await ctx.client.post(ctx.path, json=body, headers={"Idempotency-Key": str(uuid4())})
    assert blocked.status_code == 403 and blocked.json()["code"] == "statement_closed"
    app.state.access_client.has_access.return_value = False
    denied = await ctx.client.post(ctx.path, json=body, headers={"Idempotency-Key": str(uuid4())})
    assert denied.status_code == 403 and denied.json()["code"] == "insufficient_scope"
    assert await _attendance_counts(ctx) == before


@pytest.mark.parametrize("role,expected", [("teacher", 403), ("methodist", 200), ("admin", 200)])
async def test_attendance_basis_checks_all_lesson_windows_before_writes(attendance_http, role, expected):
    ctx = attendance_http
    ctx.current["user"] = User(ctx.user.id, "test", (role,))
    student, second = uuid4(), uuid4()
    async with ctx.sessions.begin() as session:
        session.add(JournalStudent(id=student, name="Студент", group_id=ctx.group))
        await session.execute(update(Lesson).where(Lesson.id == ctx.lesson).values(date=date(2026, 11, 13)))
        session.add(
            Lesson(
                id=second,
                offering_id=ctx.offering,
                date=date(2026, 11, 12),
                pair_number=2,
                lesson_type="practice",
                extra=True,
            )
        )
    before = await _attendance_counts(ctx)
    body = {
        "items": [
            {"student_id": str(student), "lesson_id": str(lesson), "required": True}
            for lesson in [ctx.lesson, second]
        ],
        "reason": " а ",
    }
    response = await ctx.client.put(ctx.basis_path, json=body)
    assert response.status_code == expected, response.text
    if expected != 200:
        assert await _attendance_counts(ctx) == before
    else:
        after = await _attendance_counts(ctx)
        assert after[0] == before[0] and after[1] == before[1] + 2 and after[2] == before[2] + 2
        assert (await ctx.client.put(ctx.basis_path, json=body)).status_code == 200
        assert await _attendance_counts(ctx) == after
        async with ctx.sessions() as session:
            audits = list(
                await session.scalars(select(AuditRecord).where(AuditRecord.entity == "attendance_basis"))
            )
            assert len(audits) == 2 and all(a.after["reason"] == "а" for a in audits)


async def test_attendance_basis_revalidates_unchanged_confirmation_after_midnight(attendance_http):
    ctx = attendance_http
    student = uuid4()
    ctx.current["time"] = datetime(2026, 12, 13, 20, 59, tzinfo=UTC)
    async with ctx.sessions.begin() as session:
        session.add(JournalStudent(id=student, name="Студент", group_id=ctx.group))
        await session.execute(update(Lesson).where(Lesson.id == ctx.lesson).values(date=date(2026, 11, 13)))
    body = {
        "items": [{"student_id": str(student), "lesson_id": str(ctx.lesson), "required": True}],
        "reason": "Основание",
    }
    assert (await ctx.client.put(ctx.basis_path, json=body)).status_code == 200
    before = await _attendance_counts(ctx)
    ctx.current["time"] = datetime(2026, 12, 13, 21, 1, tzinfo=UTC)
    refused = await ctx.client.put(ctx.basis_path, json=body)
    assert refused.status_code == 403 and refused.json()["code"] == "edit_window_expired"
    assert await _attendance_counts(ctx) == before


async def test_late_attendance_only_writes_enrolled_rows(stand):
    """Применить давнюю отметку только студенту группы без записи чужих строк и событий."""
    sessions, offering, lesson, _, _, apply = stand
    own, foreign = await _students(sessions, offering, 2)
    unknown = uuid4()
    async with sessions.begin() as session:
        (await session.get(Lesson, lesson)).date = date.today() - timedelta(days=365)
        group = (await session.get(Offering, offering)).group_id
        other = str(uuid4().int % 2**62)
        session.add(ScheduleGroup(source_id=other, title="Другая группа"))
        await session.flush()
        (await session.get(JournalStudent, foreign)).group_id = other
        session.add(Attendance(id=uuid4(), lesson_id=lesson, student_id=foreign, status="late"))
    try:
        result = await apply([{"student_id": str(i), "status": "present"} for i in (foreign, own, unknown)])
        assert result.applied == result.created == 1
        assert [(e.index, e.code) for e in result.errors] == [
            (0, "student_not_enrolled"),
            (2, "student_not_enrolled"),
        ]
        async with sessions() as session:
            marks = await session.scalars(select(Attendance).where(Attendance.lesson_id == lesson))
            assert {m.student_id: m.status for m in marks} == {own: "present", foreign: "late"}
            for payload in (AuditRecord.after, OutboxEvent.data):
                rows = await session.scalars(
                    select(payload).where(payload["lesson_id"].as_string() == str(lesson))
                )
                assert [row["student_id"] for row in rows] == [str(own)]
    finally:
        async with sessions.begin() as session:
            (await session.get(JournalStudent, foreign)).group_id = group
            await session.flush()
            await session.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == other))
