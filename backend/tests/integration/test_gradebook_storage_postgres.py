"""Проверки миграции, повторного импорта и плана чтения зачётки."""

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.events.types import GRADEBOOK_UPDATED
from app.models.gradebook import GradebookEntry, RetakeHistory, TranscriptSnapshot
from app.models.journal import JournalStudent
from app.models.outbox import OutboxEvent
from app.repositories.gradebook_repository import GradebookRepository

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def migrated_gradebook():
    """Прогнать up/down/up на выделенной тестовой базе."""
    dsn = os.getenv("LKS_GRADEBOOK_TEST_DSN")
    if not dsn:
        pytest.skip("Требуется LKS_GRADEBOOK_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_gradebook_test"):
        pytest.fail("Миграция разрешена только в PostgreSQL *_gradebook_test")
    env = {**os.environ, "APP_ENV": "dev", "LKS_DB_DSN": dsn}
    for action, target in (
        ("upgrade", "head"),
        ("downgrade", "20261207_01"),
        ("upgrade", "head"),
    ):
        subprocess.run(  # noqa: S603
            [sys.executable, "-m", "alembic", action, target], cwd=BACKEND, env=env, check=True
        )
    return dsn


@pytest.fixture
async def projection_session(migrated_gradebook):
    """Изолировать синтетические данные транзакцией."""
    engine = create_async_engine(migrated_gradebook)
    try:
        async with async_sessionmaker(engine)() as session:
            yield session
            await session.rollback()
    finally:
        await engine.dispose()


async def test_source_identity_and_out_of_order_snapshots(projection_session):
    """Перезаписать итог при исправлении и сохранить состояние пересдачи при реимпорте."""
    session = projection_session
    repo = GradebookRepository(session)
    student, other = uuid4(), uuid4()
    await session.execute(
        insert(JournalStudent), [{"id": uid, "name": "Студент"} for uid in (student, other)]
    )
    now = datetime.now(UTC)
    identity = {"source": "tandem", "external_id": "42", "observed_at": now}
    snapshot = TranscriptSnapshot(
        **identity, student_id=student, source_plan_id="19", plan_disciplines={"algebra": ["exam"]}
    )
    snapshot_id = await repo.import_projection(snapshot)
    assert await repo.import_projection(snapshot) == snapshot_id

    fields = {
        **identity,
        "student_id": student,
        "semester": 1,
        "discipline_id": "algebra",
        "discipline_name": "Алгебра",
        "teachers": [],
    }
    with pytest.raises(IntegrityError, match="ck_gradebook_entry_publication"):
        async with session.begin_nested():
            await repo.import_projection(
                GradebookEntry(**fields, publication_state="pending", result_value="5")
            )
    with pytest.raises(IntegrityError, match="ck_gradebook_entry_publication"):
        async with session.begin_nested():
            await repo.import_projection(
                GradebookEntry(**fields, publication_state="published", result_value="5")
            )

    final = GradebookEntry(
        **fields,
        publication_state="published",
        result_value="5",
        result_positive=True,
        source_result_id="700",
        source_statement_id="900",
        source_statement_closed_at=now,
    )
    entry_id = await repo.import_projection(final)
    assert entry_id == await repo.import_projection(final)
    with pytest.raises(ValueError, match="другим владельцем"):
        await repo.import_projection(
            GradebookEntry(**{**fields, "student_id": other}, publication_state="pending")
        )
    corrected = {**fields, "observed_at": now + timedelta(seconds=1)}
    assert (
        await repo.import_projection(GradebookEntry(**corrected, publication_state="correcting")) == entry_id
    )
    assert await repo.import_projection(final) == entry_id
    entry = await session.get(GradebookEntry, entry_id)
    assert (entry.publication_state, entry.result_value, entry.result_positive) == ("correcting", None, None)

    retake = RetakeHistory(
        **identity,
        gradebook_entry_id=entry_id,
        source_statement_id="901",
        source_statement_status="noMark",
    )
    retake_id = await repo.import_projection(retake)
    await session.execute(
        update(RetakeHistory).where(RetakeHistory.id == retake_id).values(local_state="in_progress")
    )
    retake.observed_at = now + timedelta(seconds=1)
    assert retake_id == await repo.import_projection(retake)
    attempt = await session.get(RetakeHistory, retake_id)
    assert (attempt.attempt_number, attempt.source_state, attempt.local_state) == (None, None, "in_progress")
    assert (await session.scalars(select(GradebookEntry.id))).all() == [entry_id]
    assert (await session.scalars(select(RetakeHistory.id))).all() == [retake_id]


async def test_entry_without_plan_emits_event_in_same_transaction(projection_session):
    """Откатить запись и её уведомление вместе у студента без снимка плана."""
    session = projection_session
    student = uuid4()
    session.add(JournalStudent(id=student, name="Студент"))
    await session.flush()
    entry = GradebookEntry(
        source="tandem",
        external_id=str(uuid4()),
        observed_at=datetime.now(UTC),
        student_id=student,
        semester=1,
        discipline_id="algebra",
        discipline_name="Алгебра",
        teachers=[],
        publication_state="pending",
    )
    events = select(OutboxEvent).where(
        OutboxEvent.event_type == GRADEBOOK_UPDATED, OutboxEvent.subject == str(student)
    )
    async with session.begin_nested() as transaction:
        entry_id = await GradebookRepository(session).import_projection(entry)
        assert await session.get(GradebookEntry, entry_id) is not None
        assert (
            await session.scalar(select(TranscriptSnapshot).where(TranscriptSnapshot.student_id == student))
            is None
        )
        event = (await session.scalars(events)).one()
        assert event.data["student_id"] == str(student)
        assert event.data["reason"] == "source_projection" and event.data["revision"]
        await transaction.rollback()
    assert await session.get(GradebookEntry, entry_id) is None
    assert (await session.scalars(events)).one_or_none() is None


async def test_student_semester_query_plan(projection_session):
    """Проверить индексный поиск строк семестра и пересдач на 24 тысячах аттестаций."""
    session = projection_session
    await session.execute(
        text("""
        INSERT INTO education.journal_student (id, name)
        SELECT md5(n::text)::uuid, 'student' FROM generate_series(1, 4000) AS n
    """)
    )
    await session.execute(
        text("""
        INSERT INTO education.gradebook_entry
            (id, student_id, source, external_id, semester, discipline_id, discipline_name,
             teachers, publication_state, observed_at)
        SELECT md5(concat(n, '-', semester))::uuid, md5(n::text)::uuid, 'test', concat(n, '-', semester),
               semester, 'algebra', 'Algebra', '[]'::jsonb, 'pending', now()
        FROM generate_series(1, 4000) AS n CROSS JOIN generate_series(1, 6) AS semester
    """)
    )
    await session.execute(
        text("""
        INSERT INTO education.retake_history
            (id, gradebook_entry_id, source, external_id, source_statement_id,
             source_statement_status, observed_at)
        SELECT id, id, source, external_id, external_id, 'noMark', observed_at
        FROM education.gradebook_entry WHERE source = 'test'
    """)
    )
    await session.execute(text("ANALYZE education.gradebook_entry, education.retake_history"))
    plan = await session.scalars(
        text("""
        EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT)
        SELECT entry.id, attempt.id
        FROM education.gradebook_entry AS entry
        LEFT JOIN education.retake_history AS attempt ON attempt.gradebook_entry_id = entry.id
        WHERE entry.student_id = md5('2000')::uuid AND entry.semester = 3
    """)
    )
    steps = "\n".join(plan)
    assert "ix_gradebook_entry_student_semester" in steps
    assert "ix_retake_history_gradebook_entry" in steps
