"""Диагностические снимки очередей событий и ведомостей."""

import asyncio
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from app.core.config import settings
from app.core.http_metrics import (
    outbox_last_success,
    outbox_oldest,
    outbox_pending,
    outbox_sample_ok,
    source_known,
    source_timestamp,
)
from app.core.logging import get_logger
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore
from app.models.outbox import OutboxEvent
from app.models.statement_support import StatementEvent
from app.models.tandem_outbox import TandemOutbox
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.schedule import SourceStatus
from app.services.snapshot_source_status import read_snapshot_source_status

logger = get_logger(__name__)


_POLL_TIMEOUT_SECONDS = 5
_POLL_INTERVAL_SECONDS = 30
_MAX_SAMPLE_AGE_SECONDS = 60


def _mark_sample(queue: str, *, ok: bool) -> None:
    # Вычислять свежесть при каждом чтении /metrics, даже если фоновый опрос остановился.
    deadline = monotonic() + _MAX_SAMPLE_AGE_SECONDS
    outbox_sample_ok.labels(queue).set_function(lambda: float(ok and monotonic() <= deadline))


async def _sample_queue(
    sessions: async_sessionmaker[AsyncSession],
    queue: str,
    created: InstrumentedAttribute[datetime],
    delivered: InstrumentedAttribute[datetime | None],
) -> None:
    try:
        async with asyncio.timeout(_POLL_TIMEOUT_SECONDS), sessions() as session:
            count, oldest = (
                await session.execute(select(func.count(), func.min(created)).where(delivered.is_(None)))
            ).one()
        if oldest is not None and oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        age = max(0.0, (now - oldest).total_seconds()) if oldest else 0.0
        outbox_pending.labels(queue).set(count)
        outbox_oldest.labels(queue).set(age)
        outbox_last_success.labels(queue).set(now.timestamp())
        _mark_sample(queue, ok=True)
        logger.info("outbox_metrics", queue=queue, pending_count=count, oldest_pending_seconds=age)
    except Exception as exc:
        # Сбой драйвера одной очереди не должен останавливать фоновый сбор остальных.
        _mark_sample(queue, ok=False)
        logger.warning("outbox_metrics_failed", queue=queue, error_type=type(exc).__name__)


async def sample_outboxes(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Записать независимые снимки ожидающих событий без содержимого сообщений."""
    await asyncio.gather(
        _sample_queue(sessions, "events", OutboxEvent.occurred_at, OutboxEvent.published_at),
        _sample_queue(sessions, "statements", StatementEvent.created_at, StatementEvent.delivered_at),
        _sample_queue(sessions, "tandem", TandemOutbox.created_at, TandemOutbox.delivered_at),
    )


async def sample_source_status(
    status_store: RedisScheduleSourceStatusStore, repository: ScheduleRepository
) -> None:
    """Зафиксировать актуальность источника без скрытия отсутствующего значения."""
    now = datetime.now(UTC)
    fields = await status_store.load()
    if settings.tandem_mode == "snapshot":
        status = await read_snapshot_source_status(repository, fields, now=now)
    else:
        status = SourceStatus.from_stored_fields(fields or {}, now=now)
    if status.lag_seconds is None:
        source_known.set(0)
    else:
        source_timestamp.set(now.timestamp() - status.lag_seconds)
        source_known.set(1)


async def monitor_outboxes(
    sessions: async_sessionmaker[AsyncSession],
    status_store: RedisScheduleSourceStatusStore,
    repository: ScheduleRepository,
) -> None:
    """Периодически снимать показатели, пока работает процесс API."""
    try:
        while True:
            await sample_outboxes(sessions)
            try:
                async with asyncio.timeout(_POLL_TIMEOUT_SECONDS):
                    await sample_source_status(status_store, repository)
            except Exception as exc:
                source_known.set(0)
                logger.warning("schedule_metrics_failed", error_type=type(exc).__name__)
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    finally:
        for queue in ("events", "statements", "tandem"):
            _mark_sample(queue, ok=False)
        source_known.set(0)
