"""Хранение состояния источника расписания в Redis."""

from datetime import UTC, datetime
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

logger = get_logger(__name__)
SOURCE_STATUS_KEY = "schedule:source-status"
SNAPSHOT_STATUS_KEY = "schedule:sync-source-status:v1:snapshot"

# Redis применяет сравнение и запись атомарно, в том числе между инстансами.
UPDATE_STATUS = """
local key, kind, at, detail = KEYS[1], ARGV[1], ARGV[2], ARGV[3]
local attempt = ARGV[4]
local function is_newer(field)
    local previous = redis.call('HGET', key, field)
    return not previous or not previous:match('^%d%d%d%d%-%d%d%-%d%dT') or at > previous
end
if kind == 'attempt' then
    if is_newer('last_attempt_at') then
        redis.call('HSET', key, 'last_attempt_at', at)
    end
    return
end

local previous_attempt = redis.call('HGET', key, 'last_result_attempt_at')
if attempt ~= '' and previous_attempt and attempt < previous_attempt then return end

if kind == 'success' and is_newer('last_success_at') then
    redis.call('HSET', key, 'last_success_at', at)
    if detail == '' then
        redis.call('HDEL', key, 'data_as_of')
    else
        redis.call('HSET', key, 'data_as_of', detail)
    end
end

local result_at = redis.call('HGET', key, 'last_result_at')
if (attempt ~= '' and (not previous_attempt or attempt > previous_attempt)) or not result_at
    or at > result_at or (at == result_at and kind == 'success') then
    redis.call('HSET', key, 'last_result_at', at)
    if attempt ~= '' then redis.call('HSET', key, 'last_result_attempt_at', attempt) end
    if kind == 'success' then
        redis.call('HDEL', key, 'last_error')
    else
        redis.call('HSET', key, 'last_error', detail)
    end
end
"""


class RedisScheduleSourceStatusStore:
    """Хранилище состояния источника расписания в Redis."""

    def __init__(self, redis: Redis, *, key: str | None = None, attempted_at: datetime | None = None) -> None:
        """Принять клиент Redis, ключ статуса и метку времени попытки запуска."""
        self._redis = redis
        self._key = key
        self._attempted_at = attempted_at

    async def record_attempt(self, attempted_at: datetime) -> None:
        """Сохранить время начала чтения Тандема."""
        await self._record("attempt", attempted_at)

    async def record_failure(self, failed_at: datetime, message: str) -> None:
        """Сохранить описание последнего сбоя чтения Тандема."""
        await self._record("failure", failed_at, message)

    async def record_success(self, succeeded_at: datetime, *, data_as_of: datetime | None = None) -> None:
        """Сохранить время успешного чтения и подтверждённую актуальность данных."""
        await self._record("success", succeeded_at, data_as_of.isoformat() if data_as_of is not None else "")

    async def _record(self, kind: str, occurred_at: datetime, detail: str = "") -> None:
        timestamp = occurred_at.astimezone(UTC).isoformat(timespec="microseconds")
        attempt = ""
        if self._attempted_at is not None:
            attempt = self._attempted_at.astimezone(UTC).isoformat(timespec="microseconds")
        try:
            await self._redis.eval(
                UPDATE_STATUS, 1, self._key or SOURCE_STATUS_KEY, kind, timestamp, detail, attempt
            )
        except RedisError as exc:
            logger.warning("schedule_source_status_write_failed", error_type=type(exc).__name__)

    async def load(self) -> dict[str, str] | None:
        """Прочитать сохранённые поля статуса источника."""
        try:
            fields = await self._redis.hgetall(self._key or SOURCE_STATUS_KEY)
            if fields and any(isinstance(k, bytes) or isinstance(v, bytes) for k, v in fields.items()):
                return {
                    (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
                        v.decode("utf-8") if isinstance(v, bytes) else str(v)
                    )
                    for k, v in fields.items()
                }
            return cast(dict[str, str], fields)
        except (RedisError, UnicodeDecodeError) as exc:
            logger.warning("schedule_source_status_read_failed", error_type=type(exc).__name__)
            return None
