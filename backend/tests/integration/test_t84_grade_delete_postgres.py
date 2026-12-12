"""Проверка мягкого удаления оценки в отдельной PostgreSQL."""

import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.deps import User
from app.models.journal import AuditRecord, Grade, Offering
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository
from app.services.journal_service import JournalService

pytestmark = pytest.mark.integration


async def test_delete_is_soft_and_audited() -> None:
    """Проверить исчезновение оценки из выдачи при сохранении записи и аудита."""
    dsn = os.environ.get("LKS_T84_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T84_TEST_DSN отдельной тестовой PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            outer = await connection.begin()
            try:
                offering, actor, student, grade_id = (uuid4() for _ in range(4))
                group = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
                now = datetime.now(UTC)
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    session.add(ScheduleGroup(source_id=group, title="Тестовая группа"))
                    await session.flush()
                    session.add(
                        Offering(
                            id=offering,
                            curriculum_unit_id=uuid4(),
                            teacher_id=actor,
                            group_id=group,
                            period_id=uuid4(),
                        )
                    )
                    await session.flush()
                    session.add(
                        Grade(
                            id=grade_id,
                            offering_id=offering,
                            student_id=student,
                            lesson_id=None,
                            value="5",
                            grade_type="current",
                            weight=Decimal("1"),
                            comment=None,
                            created_by=actor,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    await session.commit()
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    user = User(id=str(actor), login="test", roles=("teacher",))
                    await JournalService(JournalRepository(session)).delete_grade(
                        grade_id, user, "Ошибка ввода"
                    )
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    assert await JournalRepository(session).list_grades(offering, user=user) == []
                    record = await session.get(Grade, grade_id)
                    assert record is not None and record.deleted_at is not None
                    audit = await session.scalar(select(AuditRecord).where(AuditRecord.entity_id == grade_id))
                    assert audit is not None and audit.action == "deleted"
                    assert audit.before is not None and audit.before["value"] == "5"
                    assert audit.after is not None and audit.after["reason"] == "Ошибка ввода"
                    event = await session.scalar(
                        select(OutboxEvent).where(OutboxEvent.subject == str(grade_id))
                    )
                    assert event is not None and event.event_type == "grade.updated"
                    assert event.data["after"]["reason"] == "Ошибка ввода"
            finally:
                await outer.rollback()
    finally:
        await engine.dispose()
