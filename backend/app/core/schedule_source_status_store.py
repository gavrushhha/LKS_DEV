"""Хранение состояния источника расписания в Redis."""

from datetime import datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

logger = get_logger(__name__)
SOURCE_STATUS_KEY = "schedule:source-status"


class RedisScheduleSourceStatusStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def record_attempt(self, attempted_at: datetime) -> None:
        """Сохраняет время начала чтения Тандема."""
        try:
            await self._redis.hset(
                SOURCE_STATUS_KEY,
                "last_attempt_at",
                attempted_at.isoformat(),
            )
        except RedisError:
            logger.warning("schedule_source_status_write_failed")

    async def record_failure(self, message: str) -> None:
        """Сохраняет описание последнего сбоя чтения Тандема."""
        try:
            await self._redis.hset(SOURCE_STATUS_KEY, "last_error", message)
        except RedisError:
            logger.warning("schedule_source_status_write_failed")

    async def record_success(self, succeeded_at: datetime) -> None:
        """Сохраняет время успешного чтения и очищает прошлую ошибку."""
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.hset(SOURCE_STATUS_KEY, "last_success_at", succeeded_at.isoformat())
                pipe.hdel(SOURCE_STATUS_KEY, "last_error")
                await pipe.execute()
        except RedisError:
            logger.warning("schedule_source_status_write_failed")
            