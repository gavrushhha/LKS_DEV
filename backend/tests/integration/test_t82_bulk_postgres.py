"""Проверки идемпотентной записи оценок в отдельной PostgreSQL."""

import os
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.errors import ApiError
from app.models.grading_scale import GradingScale
from app.models.journal import AuditRecord, Grade, JournalStudent, Offering
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import GradeBulkRequest
from app.services.journal_service import JournalService

pytestmark = pytest.mark.integration


async def test_bulk_replay_and_partial_failure() -> None:
    """Повторить запрос и проверить сохранение оценок и аудита с откатом."""
    dsn = os.environ.get("LKS_T82_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T82_TEST_DSN отдельной тестовой PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            outer = await connection.begin()
            try:
                offering, actor, student, key = uuid4(), uuid4(), uuid4(), uuid4()
                group = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    scale_id = uuid4()
                    session.add(ScheduleGroup(source_id=group, title="Тестовая группа"))
                    session.add(GradingScale(id=scale_id, name="Тестовая шкала", values=["2", "3", "4", "5"]))
                    await session.flush()
                    session.add(
                        Offering(
                            id=offering,
                            curriculum_unit_id=uuid4(),
                            teacher_id=actor,
                            group_id=group,
                            period_id=uuid4(),
                            grading_scale_id=scale_id,
                        )
                    )
                    await session.flush()
                    session.add(JournalStudent(id=student, name="Студент", group_id=group))
                    await session.commit()
                request = GradeBulkRequest(
                    items=[
                        {
                            "student_id": str(student),
                            "value": "5",
                            "grade_type": "current",
                            "weight": 99.99,
                        },
                        {
                            "student_id": str(uuid4()),
                            "value": "4",
                            "grade_type": "current",
                            "weight": 100.0,
                        },
                        {"student_id": "invalid", "value": "4", "grade_type": "current"},
                    ]
                )
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    result = await JournalService(JournalRepository(session)).bulk_create_grades(
                        offering, actor, key, request, actor_roles=("teacher",)
                    )
                    assert result.created == 1
                    assert [error.index for error in result.errors] == [1, 2]
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    replay = await JournalService(JournalRepository(session)).bulk_create_grades(
                        offering, actor, key, request, actor_roles=("teacher",)
                    )
                    assert replay == result
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    with pytest.raises(ApiError) as error:
                        await JournalService(JournalRepository(session)).bulk_create_grades(
                            offering, actor, key, GradeBulkRequest(items=[]), actor_roles=("teacher",)
                        )
                    assert error.value.status_code == 409
                events = (
                    await connection.execute(
                        select(OutboxEvent).where(OutboxEvent.data["student_id"].as_string() == str(student))
                    )
                ).all()
                assert len(events) == 2
                payloads = {event.event_type: event.data for event in events}
                assert payloads["grade.created"]["value"] == "5"
                assert payloads["gradebook.updated"]["reason"] == "journal_grade"
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(Grade).where(Grade.offering_id == offering)
                    )
                    == 1
                )
                assert await connection.scalar(
                    select(Grade.weight).where(Grade.offering_id == offering)
                ) == Decimal("99.99")
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(AuditRecord).where(AuditRecord.actor_id == actor)
                    )
                    == 1
                )
            finally:
                await outer.rollback()
    finally:
        await engine.dispose()
