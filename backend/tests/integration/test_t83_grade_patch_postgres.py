"""Проверка изменения оценки в отдельной PostgreSQL."""

import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.rules import grade_etag
from app.models.grading_scale import GradingScale
from app.models.journal import AuditRecord, Grade, JournalStudent, Offering
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import GradePatchRequest
from app.services.journal_service import JournalService

pytestmark = pytest.mark.integration


async def test_patch_audit_and_rollback_on_postgres() -> None:
    """Проверить изменение, устаревший ETag и откат при отказе справочника."""
    dsn = os.environ.get("LKS_T83_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T83_TEST_DSN отдельной тестовой PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            outer = await connection.begin()
            try:
                offering, actor, student, grade_id, scale = (uuid4() for _ in range(5))
                group = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
                now = datetime.now(UTC)
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    session.add_all(
                        [
                            ScheduleGroup(source_id=group, title="Тестовая группа"),
                            GradingScale(id=scale, name="Тестовая шкала", values=["4", "5"]),
                        ]
                    )
                    await session.flush()
                    session.add(
                        Offering(
                            id=offering,
                            curriculum_unit_id=uuid4(),
                            teacher_id=actor,
                            group_id=group,
                            period_id=uuid4(),
                            grading_scale_id=scale,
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
                    session.add(JournalStudent(id=student, name="Тестовый студент", group_id=group))
                    await session.commit()
                actor_user = User(id=str(actor), login="test", roles=("teacher",))
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    service = JournalService(JournalRepository(session))
                    result = await service.patch_grade(
                        grade_id,
                        actor_user,
                        GradePatchRequest(value="4", comment="Причина изменения"),
                        grade_etag(grade_id, now),
                    )
                    assert result.value == "4"
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    with pytest.raises(ApiError) as error:
                        await JournalService(JournalRepository(session)).patch_grade(
                            grade_id, actor_user, GradePatchRequest(value="5"), grade_etag(grade_id, now)
                        )
                    assert error.value.status_code == 412
                await connection.execute(
                    JournalStudent.__table__.delete().where(JournalStudent.id == student)
                )
                async with AsyncSession(
                    bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session:
                    with pytest.raises(ApiError):
                        await JournalService(JournalRepository(session)).patch_grade(
                            grade_id,
                            actor_user,
                            GradePatchRequest(value="5", comment="Причина изменения"),
                            result.etag,
                        )
                events = (
                    (
                        await connection.execute(
                            select(OutboxEvent.event_type).where(OutboxEvent.subject == str(grade_id))
                        )
                    )
                    .scalars()
                    .all()
                )
                assert events == ["grade.updated"]
                assert await connection.scalar(select(Grade.value).where(Grade.id == grade_id)) == "4"
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(AuditRecord).where(AuditRecord.entity_id == grade_id)
                    )
                    == 1
                )
            finally:
                await outer.rollback()
    finally:
        await engine.dispose()
