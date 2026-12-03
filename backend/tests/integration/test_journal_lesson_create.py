"""Проверки записи занятий через репозиторий на отдельной PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.errors import ApiError
from app.models.journal import Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository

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


async def test_lesson_for_update_reads_committed_state_after_lock(journal_postgres):
    sessions, offering = journal_postgres
    lesson = make_lesson(offering)
    async with sessions.begin() as session:
        await JournalRepository(session).create_lesson(lesson)

    async with sessions.begin() as contender, asyncio.TaskGroup() as tasks:
        cached = await contender.get(Lesson, lesson.id)
        assert cached is not None and cached.topic is None
        pid = await contender.scalar(text("SELECT pg_backend_pid()"))
        repository = JournalRepository(contender)
        async with sessions.begin() as writer:
            locked = await JournalRepository(writer).get_lesson_for_update(lesson.id)
            assert locked is not None and not locked.closed
            locked.lesson.topic = "Новая тема"
            writer.add(
                Statement(
                    offering_id=offering.id, period_id=offering.period_id, version=1, status="closed", rows=[]
                )
            )
            pending = tasks.create_task(repository.get_lesson_for_update(lesson.id))
            async with asyncio.timeout(5):
                blocking_count = text("SELECT cardinality(pg_blocking_pids(:pid))")
                while not await writer.scalar(blocking_count, {"pid": pid}):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)

        updated = await pending
        assert updated is not None and updated.closed
        assert updated.offering.id == offering.id
        assert updated.lesson is cached and cached.topic == "Новая тема"
        assert await repository.get_lesson_for_update(uuid4()) is None
