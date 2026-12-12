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
from sqlalchemy import delete, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app, lifespan, purge_expired_bulk_results
from app.models.journal import (
    Attendance,
    AttendanceBulkRequestRecord,
    AuditRecord,
    BulkRequestRecord,
    Lesson,
    Offering,
    Statement,
)
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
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
        events = list(await s.scalars(
            select(OutboxEvent).where(OutboxEvent.data["lesson_id"].as_string() == str(lesson))
        ))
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
    sessions, _, lesson, _, _, apply = stand
    student, key = uuid4(), uuid4()
    body = [{"student_id": str(student), "status": "present"}]
    a, b = await asyncio.gather(apply(body, key), apply(body, key))
    assert a == b and a.created == 1
    c, d = await asyncio.gather(apply(body), apply(body))
    assert c.skipped == d.skipped == 1
    async with sessions() as s:
        assert await s.scalar(
            select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.data["lesson_id"].as_string() == str(lesson)
            )
        ) == 0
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
            json={"lesson_id": str(lesson), "items": [{"student_id": str(uuid4())}]},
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
    body = [{"student_id": str(uuid4())}]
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
    student, key = uuid4(), uuid4()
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
