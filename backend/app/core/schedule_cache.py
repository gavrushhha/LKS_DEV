"""Чтение, проверка и запись расписания в Redis."""

from __future__ import annotations

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.schemas.schedule import ScheduleList

logger = get_logger(__name__)


class ScheduleCache:
    """Кэш расписания с переходом на источник при сбоях Redis."""

    def __init__(self, redis: Redis[bytes]) -> None:
        """Принять общий клиент Redis из жизненного цикла приложения."""
        self._redis = redis

    async def get(self, key: str) -> ScheduleList | None:
        """Прочитать и проверить ответ; считать повреждённый кэш промахом."""
        try:
            payload = await self._redis.get(key)
            if payload is not None:
                result = ScheduleList.model_validate_json(payload, strict=True)
                if not {"items", "meta"}.issubset(result.model_fields_set):
                    raise ValueError("Неполный ответ в кэше расписания")
                return result
        except (RedisError, ValueError) as exc:
            logger.warning("schedule_cache_read_failed", error_type=type(exc).__name__)
        return None

    async def set(self, key: str, result: ScheduleList, ttl_seconds: int) -> None:
        """Сохранить проверенный ответ, не продлевая TTL при последующем чтении."""
        try:
            await self._redis.set(key, result.model_dump_json(), ex=ttl_seconds)
        except RedisError as exc:
            logger.warning("schedule_cache_write_failed", error_type=type(exc).__name__)

    async def invalidate(self, key: str) -> bool:
        """Удалить конкретную выборку; вернуть False при недоступности Redis."""
        try:
            await self._redis.delete(key)
        except RedisError as exc:
            logger.warning("schedule_cache_invalidation_failed", error_type=type(exc).__name__)
            return False
        return True
