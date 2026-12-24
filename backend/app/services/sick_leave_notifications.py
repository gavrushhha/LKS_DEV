"""Атомарная подготовка адресных событий о справке с повтором и дедупликацией."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid5

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.events.outbox import publish
from app.events.types import NOTIFICATION_REQUESTED
from app.integrations.sick_leave_recipients import SickLeaveRecipients
from app.models.journal import JournalStudent, Lesson, Offering
from app.models.sick_leave import SickLeave, SickLeaveNotification, SickLeaveNotificationBatch
from app.repositories.teaching import active_assignment

logger = get_logger(__name__)


async def prepare_one(
    sessions: async_sessionmaker[AsyncSession],
    recipients: SickLeaveRecipients,
) -> bool:
    """Подготовить одно готовое задание или сохранить отсрочку без частичных уведомлений."""
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        batch = await session.scalar(
            select(SickLeaveNotificationBatch)
            .where(
                SickLeaveNotificationBatch.planned_at.is_(None),
                or_(
                    SickLeaveNotificationBatch.next_attempt_at.is_(None),
                    SickLeaveNotificationBatch.next_attempt_at <= now,
                ),
            )
            .order_by(SickLeaveNotificationBatch.queued_at, SickLeaveNotificationBatch.sick_leave_id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if batch is None:
            return False
        batch.attempts += 1
        try:
            async with session.begin_nested():
                doc = await session.get(SickLeave, batch.sick_leave_id)
                if doc is None or doc.status != "submitted" or doc.consent_at is None or doc.file_id is None:
                    raise ApiError(409, "sick_leave_not_submitted", "Нет отправленной справки с согласием")
                if batch.group_id is None:
                    batch.group_id = await session.scalar(
                        select(JournalStudent.group_id).where(
                            JournalStudent.id == doc.student_id,
                        )
                    )
                if not batch.group_id:
                    raise ApiError(503, "sick_leave_group_unavailable", "Группа студента не подтверждена")
                targets = await recipients.for_group(batch.group_id)
                targets |= set(
                    await session.scalars(
                        select(Offering.teacher_id)
                        .join(
                            Lesson,
                            Lesson.offering_id == Offering.id,
                        )
                        .where(
                            Offering.group_id == batch.group_id,
                            active_assignment(),
                            Lesson.date.between(doc.from_date, doc.to_date),
                        )
                        .distinct()
                    )
                )
                existing = set(
                    await session.scalars(
                        select(SickLeaveNotification.recipient_id).where(
                            SickLeaveNotification.sick_leave_id == doc.id,
                        )
                    )
                )
                for recipient_id in sorted(targets - existing):
                    event_id = uuid5(doc.id, str(recipient_id))
                    session.add(
                        SickLeaveNotification(
                            sick_leave_id=doc.id,
                            recipient_id=recipient_id,
                            event_id=event_id,
                        )
                    )
                    await publish(
                        session,
                        NOTIFICATION_REQUESTED,
                        str(doc.id),
                        {
                            "kind": "sick_leave_submitted",
                            "sick_leave_id": str(doc.id),
                            "recipient_id": str(recipient_id),
                            "student_id": str(doc.student_id),
                            "from": doc.from_date.isoformat(),
                            "to": doc.to_date.isoformat(),
                        },
                        event_id=event_id,
                    )
                batch.planned_at = now
                batch.next_attempt_at = None
                batch.last_error_code = None
                await session.flush()
        except (ApiError, SQLAlchemyError) as exc:
            batch.next_attempt_at = datetime.now(UTC) + timedelta(
                seconds=settings.sick_leave_notification_retry_seconds
            )
            batch.last_error_code = (
                exc.code if isinstance(exc, ApiError) else "notification_outbox_unavailable"
            )
            logger.warning("sick_leave_notifications_deferred", error_code=batch.last_error_code)
        else:
            logger.info("sick_leave_notifications_prepared", recipients_count=len(targets))
    return True


async def run_notifications(
    sessions: async_sessionmaker[AsyncSession],
    recipients: SickLeaveRecipients,
    interval: float,
) -> None:
    """Непрерывно обрабатывать очередь без блокировки последующих заданий при отсрочке."""
    logger.info("sick_leave_notifications_started")
    try:
        while True:
            try:
                if await prepare_one(sessions, recipients):
                    continue
            except (SQLAlchemyError, OSError) as exc:
                logger.warning("sick_leave_notification_worker_failed", error_type=type(exc).__name__)
            await asyncio.sleep(interval)
    finally:
        logger.info("sick_leave_notifications_stopped")
