"""Хранение последних удачных выборок расписания в Redis."""

from __future__ import annotations

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.logging import get_logger
from app.schemas.schedule import ScheduleList

logger = get_logger(__name__)


class RedisScheduleSnapshotStore:
    """Сохраняет и читает резервные копии расписания."""

    def __init__(self, redis: Redis[str]) -> None:
        self._redis = redis

    async def save(self, cache_key: str, schedule: ScheduleList) -> None:
        """Сохраняет удачную выборку на настроенный срок."""
        try:
            await self._redis.set(
                f"snapshot:{cache_key}",
                schedule.model_dump_json(),
                ex=settings.schedule_snapshot_ttl_seconds,
            )
        except RedisError:
            logger.warning("schedule_snapshot_write_failed")

    async def load(self, cache_key: str) -> ScheduleList | None:
        """Возвращает сохранённую выборку, если её удалось прочитать."""
        try:
            payload = await self._redis.get(f"snapshot:{cache_key}")
            if payload is None:
                return None
            snapshot = ScheduleList.model_validate_json(payload)
            if "items" in snapshot.model_fields_set:
                return snapshot
            logger.warning("schedule_snapshot_invalid")
            return None
        except RedisError:
            logger.warning("schedule_snapshot_read_failed")
            return None
        except (ValidationError, UnicodeDecodeError):
            logger.warning("schedule_snapshot_invalid")
            return None
