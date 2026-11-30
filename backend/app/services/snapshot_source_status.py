"""Статус общего опубликованного снимка без запуска синхронизации Тандема."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.logging import get_logger
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.schedule import SourceStatus

logger = get_logger(__name__)


async def read_snapshot_source_status(
    repository: ScheduleRepository, fields: dict[str, str] | None, *, now: datetime
) -> SourceStatus:
    """Совместить историю синхронизации Т2 и время публикации активного all."""
    stored = dict(fields or {})
    # Эти поля вычисляются по опубликованному снимку, включая пустой снимок.
    stored.pop("last_success_at", None)
    stored.pop("data_as_of", None)
    try:
        async with asyncio.timeout(settings.schedule_source_timeout_seconds):
            published_at = await repository.read_publication_time()
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        logger.warning("schedule_snapshot_status_read_failed", error_type=type(exc).__name__)
        published_at = None
    if published_at is not None:
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=UTC)
        stored["last_success_at"] = published_at.isoformat()
        stored["data_as_of"] = published_at.isoformat()
    return SourceStatus.from_stored_fields(stored, now=now)
