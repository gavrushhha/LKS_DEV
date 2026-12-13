"""Диагностические снимки очередей событий и ведомостей."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.outbox import OutboxEvent
from app.models.statement_support import StatementEvent

logger = get_logger(__name__)


async def sample_outboxes(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Записать независимые снимки ожидающих событий без содержимого сообщений."""
    queries = (
        ("events", OutboxEvent.occurred_at, OutboxEvent.published_at),
        ("statements", StatementEvent.created_at, StatementEvent.delivered_at),
    )
    for queue, created, delivered in queries:
        try:
            async with sessions() as session:
                count, oldest = (
                    await session.execute(select(func.count(), func.min(created)).where(delivered.is_(None)))
                ).one()
            if oldest is not None and oldest.tzinfo is None:
                oldest = oldest.replace(tzinfo=UTC)
            age = max(0.0, (datetime.now(UTC) - oldest).total_seconds()) if oldest else 0.0
            logger.info("outbox_metrics", queue=queue, pending_count=count, oldest_pending_seconds=age)
        except (OSError, TimeoutError, SQLAlchemyError) as exc:
            logger.warning("outbox_metrics_failed", queue=queue, error_type=type(exc).__name__)


async def monitor_outboxes(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Периодически снимать показатели, пока работает процесс API."""
    while True:
        await sample_outboxes(sessions)
        await asyncio.sleep(30)
