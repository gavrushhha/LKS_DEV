"""Чтение, проверка и запись расписания в Redis."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.logging import get_logger
from app.schemas.schedule import ScheduleList

logger = get_logger(__name__)
SCHEDULE_CACHE_REVISION_KEY = "schedule:cache:revision"
_REVISION_FIELD = "_schedule_cache_revision"
_DATA_AS_OF_FIELD = "_schedule_data_as_of"
_STORE_IF_CURRENT = """
local current = redis.call('GET', KEYS[2]) or '0'
if current ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""


def create_schedule_cache_redis() -> Redis:
    """Создать клиент для процесса синхронизации; закрыть его в finally вызывающего кода."""
    return Redis.from_url(
        settings.redis_dsn.get_secret_value(),
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
        retry=Retry(NoBackoff(), 0),
    )


class ScheduleCache:
    """Кэш расписания с переходом на источник при сбоях Redis."""

    def __init__(self, redis: Redis) -> None:
        """Принять общий клиент Redis из жизненного цикла приложения."""
        self._redis = redis

    async def get_revision(self) -> str | None:
        """Прочитать поколение кэша; None означает обход недоступного Redis."""
        try:
            value = await self._redis.get(SCHEDULE_CACHE_REVISION_KEY)
            if value is None:
                return "0"
            if isinstance(value, bytes):
                value = value.decode("ascii")
            if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
                raise ValueError("Некорректное поколение кэша расписания")
            return value
        except (RedisError, ValueError) as exc:
            logger.warning("schedule_cache_revision_unavailable", error_type=type(exc).__name__)
            return None

    async def get(self, key: str, revision: str | None = None) -> ScheduleList | None:
        """Прочитать и проверить ответ; считать повреждённый кэш промахом."""
        try:
            if revision is None:
                revision = await self.get_revision()
            if revision is None:
                return None
            payload = await self._redis.get(key)
            if payload is not None:
                metadata = json.loads(payload)
                if not isinstance(metadata, dict) or metadata.get(_REVISION_FIELD) != revision:
                    return None
                result = ScheduleList.model_validate_json(payload, strict=True)
                if not {"items", "meta"}.issubset(result.model_fields_set):
                    raise ValueError("Неполный ответ в кэше расписания")
                raw_data_as_of = metadata.get(_DATA_AS_OF_FIELD)
                if isinstance(raw_data_as_of, str):
                    result.data_as_of = datetime.fromisoformat(raw_data_as_of)
                return result
        except (RedisError, ValueError) as exc:
            logger.warning("schedule_cache_read_failed", error_type=type(exc).__name__)
        return None

    async def set(
        self, key: str, result: ScheduleList, ttl_seconds: int, *, revision: str | None = None
    ) -> None:
        """Сохранить проверенный ответ, не продлевая TTL при последующем чтении."""
        try:
            if revision is None:
                revision = await self.get_revision()
            if revision is None:
                return
            extra_fields: dict[str, str] = {_REVISION_FIELD: revision}
            if result.data_as_of is not None:
                extra_fields[_DATA_AS_OF_FIELD] = result.data_as_of.isoformat()
            payload = json.dumps(
                result.model_dump(mode="json") | extra_fields,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            # Проверка поколения и SET атомарны: старый запрос не восстановит удалённый кэш.
            await self._redis.eval(
                _STORE_IF_CURRENT, 2, key, SCHEDULE_CACHE_REVISION_KEY, revision, payload, str(ttl_seconds)
            )
        except RedisError as exc:
            logger.warning("schedule_cache_write_failed", error_type=type(exc).__name__)

    async def invalidate(self, key: str | bytes) -> bool:
        """Удалить конкретную выборку; вернуть False при недоступности Redis."""
        try:
            await self._redis.delete(key)
        except RedisError as exc:
            logger.warning("schedule_cache_invalidation_failed", error_type=type(exc).__name__)
            return False
        return True

    async def invalidate_all(self) -> bool:
        """Сменить поколение и удалить свежие выборки после публикации снимка Т2."""
        try:
            async with asyncio.timeout(2):
                # Старые записи сразу перестают читаться, даже пока SCAN ещё их обходит.
                await self._redis.incr(SCHEDULE_CACHE_REVISION_KEY)
                processed = 0
                batch: list[str | bytes] = []
                async for value in self._redis.scan_iter(match="schedule:v1:*", count=200):
                    key = value if isinstance(value, str | bytes) else str(value)
                    batch.append(key)
                    if len(batch) >= 200:
                        await self._redis.delete(*batch)
                        processed += len(batch)
                        batch.clear()
                if batch:
                    await self._redis.delete(*batch)
                    processed += len(batch)
            logger.info("schedule_cache_invalidated", keys_processed=processed)
            return True
        except (RedisError, TimeoutError) as exc:
            logger.warning("schedule_cache_invalidation_failed", error_type=type(exc).__name__)
            return False
