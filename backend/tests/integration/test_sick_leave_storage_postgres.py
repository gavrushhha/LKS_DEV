"""Проверки хранения справок и обратимости миграции на PostgreSQL."""

import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.journal import Lesson, Offering
from app.models.sick_leave import (
    SickLeave,
    SickLeaveLesson,
    SickLeaveNotification,
    SickLeaveNotificationBatch,
    SickLeaveUpload,
)

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def sick_leave_dsn():
    """Подготовить только явно выделенную тестовую базу и проверить up/down/up."""
    dsn = os.getenv("LKS_SICK_LEAVE_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна отдельная PostgreSQL в LKS_SICK_LEAVE_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and (url.database or "").endswith("_test")
    for action, target in (("upgrade", "head"), ("downgrade", "20261215_01"), ("upgrade", "head")):
        subprocess.run(  # noqa: S603
            [sys.executable, "-m", "alembic", action, target],
            cwd=BACKEND,
            env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
            check=True,
        )
    return dsn


@pytest.fixture
async def storage(sick_leave_dsn):
    """Изолировать каждый сценарий внешней транзакцией."""
    engine = create_async_engine(sick_leave_dsn)
    try:
        async with engine.connect() as connection, connection.begin():
            sessions = async_sessionmaker(
                connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            async with sessions() as session:
                yield session
            await connection.rollback()
    finally:
        await engine.dispose()


def document(**changes):
    """Создать справку с односуточным периодом без персональных данных."""
    return SickLeave(
        **({"student_id": uuid4(), "from_date": date(2026, 12, 1), "to_date": date(2026, 12, 1)} | changes)
    )


async def test_draft_and_submission_round_trip(storage):
    """Сохранить черновик, затем отправить его с файлом и согласием."""
    leave = document(note="Тестовая заметка")
    storage.add(leave)
    await storage.flush()
    assert leave.status == "draft" and leave.consent_at is None
    consent = datetime.now(UTC)
    leave.file_id, leave.consent_at, leave.status = uuid4(), consent, "submitted"
    await storage.flush()
    await storage.refresh(leave)
    assert leave.status == "submitted" and leave.consent_at == consent
    assert leave.note == "Тестовая заметка"


@pytest.mark.parametrize(
    "changes,constraint",
    [
        ({"to_date": date(2026, 11, 30)}, "ck_sick_leave_period"),
        ({"status": "submitted", "file_id": uuid4()}, "ck_sick_leave_submitted_consent"),
        ({"status": "submitted", "consent_at": datetime.now(UTC)}, "ck_sick_leave_submitted_file"),
        ({"status": "unexpected"}, "ck_sick_leave_status"),
    ],
)
async def test_invalid_insert_is_rejected_by_database(storage, changes, constraint):
    """Отклонить некорректную справку независимо от будущей валидации API."""
    with pytest.raises(IntegrityError, match=constraint):
        async with storage.begin_nested():
            storage.add(document(**changes))
            await storage.flush()


async def test_direct_sql_cannot_submit_or_revoke_consent(storage):
    """Применить запрет и при обновлении прямым SQL, включая отзыв согласия."""
    leave = document(file_id=uuid4())
    storage.add(leave)
    await storage.flush()
    with pytest.raises(IntegrityError, match="ck_sick_leave_submitted_consent"):
        async with storage.begin_nested():
            await storage.execute(
                update(SickLeave).where(SickLeave.id == leave.id).values(status="submitted")
            )
    leave.status, leave.consent_at = "submitted", datetime.now(UTC)
    await storage.flush()
    with pytest.raises(IntegrityError, match="ck_sick_leave_submitted_consent"):
        async with storage.begin_nested():
            await storage.execute(update(SickLeave).where(SickLeave.id == leave.id).values(consent_at=None))


async def test_unique_lesson_links_and_foreign_keys(storage):
    """Не допустить дублирование связи и ссылки на отсутствующее занятие."""
    leave = document()
    storage.add(leave)
    group_id = str(uuid4().int % 10**18)
    await storage.execute(
        text("INSERT INTO education.schedule_group(source_id) VALUES (:group_id)"), {"group_id": group_id}
    )
    storage.add(
        Offering(
            id=(offering := uuid4()),
            curriculum_unit_id=uuid4(),
            teacher_id=uuid4(),
            group_id=group_id,
            period_id=uuid4(),
        )
    )
    await storage.flush()
    lesson = Lesson(
        id=uuid4(),
        offering_id=offering,
        date=date(2026, 12, 1),
        pair_number=1,
        lesson_type="lecture",
        extra=True,
    )
    storage.add(lesson)
    await storage.flush()
    storage.add(SickLeaveLesson(sick_leave_id=leave.id, lesson_id=lesson.id))
    await storage.flush()
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            await storage.execute(
                text("INSERT INTO app.sick_leave_lesson VALUES (:sick, :lesson)"),
                {"sick": leave.id, "lesson": lesson.id},
            )
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(SickLeaveLesson(sick_leave_id=leave.id, lesson_id=uuid4()))
            await storage.flush()
    assert await storage.scalar(select(SickLeaveLesson.lesson_id)) == lesson.id


async def test_migration_tables_match_models(storage):
    """Сверить состав столбцов миграции с моделями и наличие прежнего журнала."""
    connection = await storage.connection()
    for model in (
        SickLeave,
        SickLeaveLesson,
        SickLeaveUpload,
        SickLeaveNotification,
        SickLeaveNotificationBatch,
    ):
        columns = await connection.run_sync(
            lambda conn, model=model: inspect(conn).get_columns(model.__tablename__, schema="app")
        )
        assert {column["name"] for column in columns} == set(model.__table__.columns.keys())
    assert await connection.run_sync(lambda conn: inspect(conn).has_table("thesis_work", schema="app"))
    assert await connection.run_sync(lambda conn: inspect(conn).has_table("lesson", schema="education"))
