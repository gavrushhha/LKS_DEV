"""Проверки записи занятий через репозиторий на отдельной PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.main import app
from app.models.journal import AuditRecord, Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import LessonPatch
from app.services import journal_service
from app.services.journal_service import JournalService

pytestmark = pytest.mark.integration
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


async def test_create_checks_latest_statement_in_offering_period(journal_postgres):
    sessions, offering = journal_postgres
    async with sessions.begin() as session:
        session.add_all(
            Statement(offering_id=offering.id, period_id=period_id, version=version, status=status, rows=[])
            for period_id, version, status in (
                (uuid4(), 99, "signed"),
                (offering.period_id, 1, "closed"),
                (offering.period_id, 2, "formed"),
            )
        )
    async with sessions.begin() as session:
        await JournalRepository(session).create_lesson(make_lesson(offering))
        session.add(
            Statement(
                offering_id=offering.id, period_id=offering.period_id, version=3, status="signed", rows=[]
            )
        )
    async with sessions.begin() as session:
        with pytest.raises(ApiError) as error:
            await JournalRepository(session).create_lesson(make_lesson(offering, pair_number=2))
        assert (error.value.status_code, error.value.code) == (409, "statement_closed")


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
        entry = records.one_or_none()
        if days == 30:
            assert entry is None
        else:
            assert entry is not None
            assert (entry.entity, entry.action, str(entry.actor_id), entry.created_at) == (
                "lesson",
                "update",
                methodist.id,
                now,
            )
            assert entry.before == {"topic": None, "lesson_type": "practice"}
            assert entry.after == {"topic": "Новая тема", "lesson_type": "lab", "comment": "Уточнение темы"}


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

    def assert_problem(response, status, code):
        assert (response.status_code, response.json()["code"]) == (status, code)
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["trace_id"] == response.headers["X-Request-ID"]

    assert_problem(await client.patch(patch_url, json={}), 401, "unauthorized")
    user = User(id=str(offering.teacher_id), login="owner", roles=("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    (original,) = (await client.get(get_url)).json()
    headers = {"If-Match": original["etag"]}
    assert_problem(await client.patch(patch_url, json={}), 400, "validation_error")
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
        session.add(
            Statement(
                offering_id=offering.id, period_id=offering.period_id, version=1, status="signed", rows=[]
            )
        )
    user = User(id=str(uuid4()), login="methodist", roles=("methodist",))
    assert_problem(await client.patch(patch_url, json=change, headers=headers), 403, "statement_closed")
