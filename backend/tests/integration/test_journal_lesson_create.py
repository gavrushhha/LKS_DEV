"""Проверки записи занятий через репозиторий на отдельной PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.core.schedule_cache import ScheduleCache
from app.main import app
from app.models.journal import AuditRecord, Lesson, Offering, Statement
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotScheduleEntry,
)
from app.repositories.journal_repository import JournalRepository
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.common import PageMeta, Ref
from app.schemas.journal import LessonPatch
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceInfo
from app.services import journal_service
from app.services.journal_service import JournalService
from app.services.lks_schedule_source import LksScheduleSource
from app.services.schedule_service import ScheduleService, ScheduleSource

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("trusted_resource_access")]
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
async def journal_postgres():
    dsn = os.getenv("LKS_T61_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную LKS_T61_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    group_id = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
    offering = Offering(curriculum_unit_id=uuid4(), teacher_id=uuid4(), group_id=group_id, period_id=uuid4())
    try:
        async with sessions.begin() as session:
            session.add(ScheduleGroup(source_id=group_id, title="test"))
            await session.flush()
            session.add(offering)

        try:
            yield sessions, offering
        finally:
            async with sessions.begin() as session:
                lesson_ids = select(Lesson.id).where(Lesson.offering_id == offering.id)
                await session.execute(
                    delete(AuditRecord).where(
                        AuditRecord.entity == "lesson", AuditRecord.entity_id.in_(lesson_ids)
                    )
                )
                await session.execute(
                    delete(OutboxEvent).where(OutboxEvent.data["offering_id"].as_string() == str(offering.id))
                )
                await session.execute(delete(Lesson).where(Lesson.offering_id == offering.id))
                await session.execute(delete(Statement).where(Statement.offering_id == offering.id))
                await session.delete(offering)
                await session.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == group_id))
    finally:
        await engine.dispose()


def make_lesson(offering, *, external_id=None, pair_number=1):
    return Lesson(
        offering_id=offering.id,
        schedule_entry_external_id=external_id,
        date=date(2026, 9, 1),
        pair_number=pair_number,
        lesson_type="practice",
        extra=external_id is None,
    )


async def assert_duplicate(session, lesson):
    with pytest.raises(ApiError) as error:
        await JournalRepository(session).create_lesson(lesson)
    assert (error.value.status_code, error.value.code) == (409, "duplicate_entry")


async def test_concurrent_lesson_create_writes_only_one_row(journal_postgres):
    sessions, offering = journal_postgres
    async with sessions.begin() as contender, asyncio.TaskGroup() as tasks:
        pid = await contender.scalar(text("SELECT pg_backend_pid()"))
        async with sessions.begin() as writer:
            await JournalRepository(writer).create_lesson(make_lesson(offering, external_id="source-1"))
            tasks.create_task(assert_duplicate(contender, make_lesson(offering, external_id="source-1")))
            async with asyncio.timeout(5):
                blocking_count = text("SELECT cardinality(pg_blocking_pids(:pid))")
                # Состояние блокировки меняется на стороне PostgreSQL.
                while not await writer.scalar(blocking_count, {"pid": pid}):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)

    async with sessions.begin() as session:
        await assert_duplicate(session, make_lesson(offering))
        await assert_duplicate(session, make_lesson(offering, external_id="source-1", pair_number=2))
        lessons = (await session.scalars(select(Lesson).where(Lesson.offering_id == offering.id))).all()
        assert len(lessons) == 1 and lessons[0].schedule_entry_external_id == "source-1"
        events = list(
            await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(lessons[0].id)))
        )
        assert len(events) == 1 and events[0].event_type == "lesson.created"


async def test_create_preserves_closed_period_across_statements(journal_postgres):
    sessions, offering = journal_postgres
    async with sessions.begin() as session:
        session.add_all(
            Statement(offering_id=offering.id, period_id=period_id, version=version, status=status, rows=[])
            for period_id, version, status in (
                (uuid4(), 99, "signed"),
                (offering.period_id, 1, "closed"),
                (offering.period_id, 2, "draft"),
            )
        )
    async with sessions.begin() as session:
        with pytest.raises(ApiError) as error:
            await JournalRepository(session).create_lesson(make_lesson(offering))
        assert (error.value.status_code, error.value.code) == (403, "statement_closed")
        session.add(
            Statement(
                offering_id=offering.id, period_id=offering.period_id, version=3, status="signed", rows=[]
            )
        )
    async with sessions.begin() as session:
        with pytest.raises(ApiError) as error:
            await JournalRepository(session).create_lesson(make_lesson(offering, pair_number=2))
        assert (error.value.status_code, error.value.code) == (403, "statement_closed")


def assert_problem(response, status, code):
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["trace_id"] == response.headers["X-Request-ID"]


async def test_post_lesson_checks_schedule_and_commits_audit(client, journal_postgres, monkeypatch):
    sessions, offering = journal_postgres
    today = datetime.now(UTC).date()
    url = f"/api/v1/journal/offerings/{offering.id}/lessons"
    body = {"date": today.isoformat(), "pair_number": 2, "lesson_type": "lab"}
    user = User(id=str(offering.teacher_id), login="owner", roles=("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    source = AsyncMock(spec=ScheduleSource)
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = None
    monkeypatch.setattr(app.state, "schedule_service", ScheduleService(source, cache), raising=False)
    entry = ScheduleEntry(
        id="source-entry",
        date=today,
        pair_number=2,
        lesson_type="lab",
        week_parity="every",
        group=Ref(id=offering.group_id, name="Test group"),
        source=SourceInfo(system="tandem"),
    )
    scheduled = body | {"schedule_entry_external_id": entry.id}
    for entries, payload in (
        ([], scheduled),
        ([entry.model_copy(update={"is_cancelled": True})], scheduled),
        ([entry.model_copy(update={"group": Ref(id="1", name="Another group")})], scheduled),
        ([entry], scheduled | {"pair_number": 3}),
    ):
        source.fetch_entry.return_value = ScheduleList(items=entries, meta=PageMeta(limit=1))
        assert_problem(await client.post(url, json=payload), 422, "business_rule_violation")
    source.fetch_entry.side_effect = ConnectionError
    assert_problem(await client.post(url, json=scheduled), 503, "schedule_source_unavailable")
    source.fetch_entry.side_effect = None

    responses = await asyncio.gather(client.post(url, json=scheduled), client.post(url, json=scheduled))
    created, duplicate = sorted(responses, key=lambda response: response.status_code)
    assert created.status_code == 201 and created.json()["extra"] is False
    assert source.fetch_entry.call_args.kwargs["user"].schedule_group_ids == (offering.group_id,)
    assert (await client.get(url)).json() == [created.json()]
    assert_problem(duplicate, 409, "duplicate_entry")
    async with sessions.begin() as session:
        audit = (
            await session.scalars(
                select(AuditRecord)
                .join(Lesson, Lesson.id == AuditRecord.entity_id)
                .where(Lesson.offering_id == offering.id)
            )
        ).one()
        assert (audit.action, audit.before, audit.actor_id) == ("create", None, offering.teacher_id)
        assert audit.after == {
            **{key: value for key, value in created.json().items() if key not in {"closed", "etag"}},
            "group_id": offering.group_id,
        }
        session.add(
            Statement(
                offering_id=offering.id, period_id=offering.period_id, version=1, status="closed", rows=[]
            )
        )

    source.reset_mock()
    source.fetch_entry.side_effect = ConnectionError
    assert_problem(await client.post(url, json=scheduled), 403, "statement_closed")
    source.fetch_entry.assert_not_awaited()


async def test_lesson_mutations_roll_back_if_audit_insert_fails(client, journal_postgres, monkeypatch):
    sessions, offering = journal_postgres
    lesson = make_lesson(offering)
    lesson.date = datetime.now(UTC).date()
    async with sessions.begin() as session:
        await JournalRepository(session).create_lesson(lesson)
    url = f"/api/v1/journal/offerings/{offering.id}/lessons"
    user = User(id=str(offering.teacher_id), login="owner", roles=("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    original = (await client.get(url)).json()[0]

    add_audit = JournalRepository.add_audit

    def reject_audit(repository, record):
        record.actor_id = None  # Нарушаем NOT NULL при вставке записи аудита.
        add_audit(repository, record)

    monkeypatch.setattr(JournalRepository, "add_audit", reject_audit)
    body = {"date": lesson.date.isoformat(), "pair_number": 2, "lesson_type": "lab", "extra": True}
    body["comment"] = "Дополнительная консультация"
    assert_problem(await client.post(url, json=body), 500, "internal_error")
    edited = await client.patch(
        f"/api/v1/journal/lessons/{lesson.id}", json={"topic": "Тема"}, headers={"If-Match": original["etag"]}
    )
    assert_problem(edited, 500, "internal_error")
    assert (await client.get(url)).json() == [original]
    async with sessions() as session:
        events = list(
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.data["offering_id"].as_string() == str(offering.id))
            )
        )
        assert len(events) == 1 and events[0].subject == str(lesson.id)


@pytest.mark.parametrize("days", [30, 31])
async def test_lesson_patch_edit_window_and_audit(journal_postgres, monkeypatch, days):
    sessions, offering = journal_postgres
    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    monkeypatch.setattr(journal_service, "datetime", SimpleNamespace(now=lambda tz: now))
    lesson = make_lesson(offering)
    lesson.date = now.date() - timedelta(days=days)
    lesson.homework = "Первое задание"
    owner = User(id=str(offering.teacher_id), login="owner", roles=("teacher",))
    methodist = User(id=str(uuid4()), login="methodist", roles=("methodist",))
    changes = LessonPatch(topic="Новая тема", lesson_type="lab")

    async with sessions.begin() as session:
        repository = JournalRepository(session)
        await repository.create_lesson(lesson)
        service = JournalService(repository)
        (original,) = await service.list_lessons(owner, offering.id, date_from=None, date_to=None)
    async with sessions.begin() as session:
        service = JournalService(JournalRepository(session))
        if days == 30:
            updated = await service.patch_lesson(owner, lesson.id, changes, original.etag)
        else:
            with pytest.raises(ApiError) as expired:
                await service.patch_lesson(owner, lesson.id, changes, original.etag)
            assert (expired.value.status_code, expired.value.code) == (403, "insufficient_scope")
            for body in (changes, LessonPatch(topic="Новая тема", comment=" \t")):
                with pytest.raises(ApiError) as missing:
                    await service.patch_lesson(methodist, lesson.id, body, original.etag)
                assert (missing.value.status_code, missing.value.code) == (422, "business_rule_violation")
            justified = LessonPatch(topic="Новая тема", lesson_type="lab", comment=" Уточнение темы ")
            updated = await service.patch_lesson(methodist, lesson.id, justified, original.etag)

        assert (updated.topic, updated.lesson_type, updated.homework) == (
            "Новая тема",
            "lab",
            original.homework,
        )
        assert updated.etag != original.etag
        for body in (LessonPatch(), changes):
            unchanged = await service.patch_lesson(methodist, lesson.id, body, updated.etag)
            assert unchanged == updated

    async with sessions.begin() as session:
        service = JournalService(JournalRepository(session))
        (persisted,) = await service.list_lessons(owner, offering.id, date_from=None, date_to=None)
        assert persisted == updated and persisted.etag == updated.etag
        records = await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == lesson.id))
        entry = records.one()
        actor = owner if days == 30 else methodist
        assert (entry.entity, entry.action, str(entry.actor_id), entry.created_at) == (
            "lesson",
            "update",
            actor.id,
            now,
        )
        assert entry.before["topic"] is None and entry.before["lesson_type"] == "practice"
        assert (
            entry.before["offering_id"] == str(offering.id) and entry.before["group_id"] == offering.group_id
        )
        after = {"topic": "Новая тема", "lesson_type": "lab"}
        if days == 31:
            after["comment"] = "Уточнение темы"
        assert all(entry.after[field] == value for field, value in after.items())
        assert entry.after["id"] == str(lesson.id)


async def test_patch_lesson_api_and_concurrent_etags(client, journal_postgres, monkeypatch):
    sessions, offering = journal_postgres
    lesson = make_lesson(offering)
    lesson.date = datetime.now(UTC).date()
    async with sessions.begin() as session:
        await JournalRepository(session).create_lesson(lesson)
    get_url = f"/api/v1/journal/offerings/{offering.id}/lessons"
    patch_url = f"/api/v1/journal/lessons/{lesson.id}"
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)

    assert_problem(await client.patch(patch_url, json={}), 401, "unauthorized")
    user = User(id=str(offering.teacher_id), login="owner", roles=("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    (original,) = (await client.get(get_url)).json()
    headers = {"If-Match": original["etag"]}
    assert_problem(await client.patch(patch_url, json={}), 400, "validation_error")
    weak = await client.patch(patch_url, json={}, headers={"If-Match": "W/" + original["etag"]})
    assert_problem(weak, 412, "precondition_failed")
    assert weak.headers["ETag"] == original["etag"]
    bad_values = {"topic": "x" * 501, "lesson_type": "invalid", "homework": "x" * 5001, "comment": "x" * 2001}
    for field, value in bad_values.items():
        for invalid in (None, value):
            bad = await client.patch(patch_url, json={field: invalid}, headers=headers)
            assert_problem(bad, 400, "validation_error")
    missing = await client.patch(f"/api/v1/journal/lessons/{uuid4()}", json={}, headers=headers)
    assert_problem(missing, 404, "not_found")
    user = User(id=str(uuid4()), login="other", roles=("teacher",))
    assert_problem(await client.patch(patch_url, json={}, headers=headers), 403, "insufficient_scope")
    user = User(id=str(offering.teacher_id), login="owner", roles=("teacher",))

    first_body, second_body = {"topic": "Тема"}, {"homework": "Задание"}
    async with asyncio.TaskGroup() as tasks:
        async with sessions.begin() as gate:
            await JournalRepository(gate).get_lesson_for_update(lesson.id)
            first_task = tasks.create_task(client.patch(patch_url, json=first_body, headers=headers))
            second_task = tasks.create_task(client.patch(patch_url, json=second_body, headers=headers))
            waiting = text("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted")
            async with asyncio.timeout(5):
                while await gate.scalar(waiting) < 2:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
    first, second = first_task.result(), second_task.result()
    updated, stale = sorted((first, second), key=lambda response: response.status_code)
    assert updated.status_code == 200
    assert_problem(stale, 412, "precondition_failed")
    (current,) = (await client.get(get_url)).json()
    change = first_body if updated is first else second_body
    assert current == updated.json() == original | change | {"etag": current["etag"]}
    assert current["etag"] == updated.headers["ETag"] == stale.headers["ETag"] != original["etag"]

    async with sessions.begin() as session:
        audit = (await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == lesson.id))).one()
        assert all(audit.after[field] == value for field, value in change.items())
        assert audit.after["offering_id"] == str(offering.id)
        session.add(
            Statement(
                offering_id=offering.id, period_id=offering.period_id, version=1, status="signed", rows=[]
            )
        )
    user = User(id=str(uuid4()), login="methodist", roles=("methodist",))
    assert_problem(await client.patch(patch_url, json=change, headers=headers), 403, "statement_closed")


async def test_extra_requires_audited_reason(client, journal_postgres, monkeypatch):
    sessions, offering = journal_postgres
    user = User(str(offering.teacher_id), "owner", ("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    url = f"/api/v1/journal/offerings/{offering.id}/lessons"
    body = {"date": "2026-09-01", "pair_number": 1, "lesson_type": "lab"}
    async with sessions() as session:
        audits = (
            select(func.count()).select_from(AuditRecord).where(AuditRecord.actor_id == offering.teacher_id)
        )
        for values in ({}, {"comment": ""}, {"comment": "  ", "extra": False}, {"extra": True}):
            assert_problem(await client.post(url, json=body | values), 422, "business_rule_violation")
        assert await session.scalar(audits) == 0
        assert not await session.scalar(select(Lesson.id).where(Lesson.offering_id == offering.id))
        response = await client.post(url, json=body | {"extra": False, "comment": "  Причина  "})
        assert response.status_code == 201 and response.json()["extra"]
        assert await session.scalar(
            select(AuditRecord.after).where(AuditRecord.actor_id == offering.teacher_id)
        ) == {
            **{key: value for key, value in response.json().items() if key not in {"closed", "etag"}},
            "comment": "Причина",
            "group_id": offering.group_id,
        }


async def test_scheduled_post_with_single_connection(client, journal_postgres, monkeypatch):
    sessions, offering = journal_postgres
    engine = create_async_engine(
        os.environ["LKS_T61_TEST_DSN"], pool_size=1, max_overflow=0, pool_timeout=0.2
    )
    single = async_sessionmaker(engine, expire_on_commit=False)
    user = User(str(offering.teacher_id), "owner", ("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setattr(app.state, "db_sessions", single, raising=False)
    now = datetime.now(UTC)
    day = now.date()
    snapshot = ScheduleSnapshot(
        id=uuid4(),
        scope=f"group:{offering.group_id}:{day}:{day}",
        status="ready",
        started_at=now,
        completed_at=now,
    )
    entry_id = offering.group_id
    async with sessions.begin() as db:
        db.add(snapshot)
        await db.flush()
        db.add(
            SnapshotScheduleEntry(
                snapshot_id=snapshot.id,
                source_id=entry_id,
                lesson_date=day,
                pair_number=1,
                week_parity="every",
                lesson_type="lab",
            )
        )
        await db.flush()
        db.add(
            SnapshotEntryAcademicGroup(snapshot_id=snapshot.id, entry_id=entry_id, group_id=offering.group_id)
        )
        db.add(ActiveScheduleSnapshot(scope=snapshot.scope, snapshot_id=snapshot.id))
    try:
        cache = AsyncMock(spec=ScheduleCache)
        cache.get_revision.return_value = None
        schedule = ScheduleService(LksScheduleSource(ScheduleRepository(single)), cache)
        monkeypatch.setattr(app.state, "schedule_service", schedule, raising=False)
        url = f"/api/v1/journal/offerings/{offering.id}/lessons"
        body = {
            "date": day.isoformat(),
            "pair_number": 1,
            "lesson_type": "lab",
            "schedule_entry_external_id": entry_id,
        }
        response = await client.post(url, json=body)
        assert response.status_code == 201, response.text
        assert response.json()["extra"] is False
        async with engine.connect():
            assert_problem(await client.get("/api/v1/journal/offerings"), 503, "schedule_source_unavailable")
    finally:
        await engine.dispose()
        async with sessions.begin() as db:
            await db.execute(
                delete(ActiveScheduleSnapshot).where(ActiveScheduleSnapshot.snapshot_id == snapshot.id)
            )
            await db.delete(snapshot)


async def test_offering_names_follow_dictionary_schema(client, journal_postgres, monkeypatch):
    sessions, offering = journal_postgres
    user = User(str(offering.teacher_id), "owner", ("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    async with sessions() as db:
        monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
        for table in ("schedule_group", "schedule_teacher", "schedule_discipline"):
            await db.execute(text(f"CREATE TABLE IF NOT EXISTS public.{table} (LIKE education.{table})"))
        for schema in ("public", "education"):
            group_id = offering.group_id
            if schema == "public":
                await db.execute(
                    text("INSERT INTO public.schedule_group (source_id, title) VALUES (:id, 'public')"),
                    {"id": group_id},
                )
            else:
                await db.execute(
                    text("UPDATE education.schedule_group SET title='education' WHERE source_id=:id"),
                    {"id": group_id},
                )
            options = {"schema_translate_map": {"education": schema}}
            await db.execute(
                insert(ScheduleTeacher).values(
                    source_id=group_id, role_guid=str(offering.teacher_id), last_name=schema
                ),
                execution_options=options,
            )
            await db.execute(
                insert(ScheduleDiscipline).values(
                    source_id=group_id, source_guid=str(offering.curriculum_unit_id), title=schema
                ),
                execution_options=options,
            )
        for schema in ("public", "education"):
            monkeypatch.setattr(settings, "dictionary_db_schema", schema)
            page = await client.get("/api/v1/journal/offerings")
            assert page.status_code == 200, page.text
            (item,) = page.json()["items"]
            assert item["id"] == str(offering.id)
            assert [item[key]["name"] for key in ("discipline", "group", "teacher")] == [schema] * 3


async def test_lesson_patch_locks_offering_before_lesson(journal_postgres):
    """Запрос Т7 не блокирует занятие, пока Т9 удерживает дисциплину."""
    sessions, offering = journal_postgres
    lesson = make_lesson(offering)
    async with sessions.begin() as session:
        await JournalRepository(session).create_lesson(lesson)

    async def take_patch_locks():
        async with sessions.begin() as session:
            return await JournalRepository(session).get_lesson_for_update(lesson.id)

    async with asyncio.TaskGroup() as tasks:
        async with sessions.begin() as attendance_tx:
            await attendance_tx.scalar(
                select(Offering.id).where(Offering.id == offering.id).with_for_update()
            )
            patch = tasks.create_task(take_patch_locks())
            async with asyncio.timeout(5):
                while not await attendance_tx.scalar(  # noqa: ASYNC110
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks AS waiting JOIN pg_locks AS held "
                        "USING (transactionid) WHERE NOT waiting.granted AND held.granted "
                        "AND held.pid = pg_backend_pid())"
                    )
                ):
                    await asyncio.sleep(0.01)
            await attendance_tx.execute(text("SET LOCAL lock_timeout = '1s'"))
            assert (
                await attendance_tx.scalar(select(Lesson.id).where(Lesson.id == lesson.id).with_for_update())
                == lesson.id
            )
    assert patch.result() is not None
