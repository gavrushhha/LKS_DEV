"""Чтение времени пар из загруженного расписания и кэширование в Redis."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.core.schedule_cache import SCHEDULE_CACHE_REVISION_KEY, ScheduleCache
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.schedule import BellPair, BellSchedule
from app.services.schedule_circuit_breaker import SOURCE_UNAVAILABLE_ERRORS, ScheduleCircuitBreaker

logger = get_logger(__name__)
_CATALOG = TypeAdapter(list[BellSchedule])
_STORE = """
if (redis.call('GET', KEYS[2]) or '0') ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
redis.call('SET', KEYS[3], ARGV[2], 'EX', ARGV[4])
return 1
"""


@dataclass(frozen=True)
class BellScheduleResult:
    """Набор интервалов и подтверждённое время публикации исходного снимка."""

    schedules: list[BellSchedule]
    data_as_of: datetime | None = None
    is_stale: bool = False


def catalog_from_intervals(intervals: list[tuple[int, str, str]]) -> list[BellSchedule]:
    """Убрать повторы, сохранив все подтверждённые варианты времени одинакового номера."""
    pairs = [BellPair(number=n, starts_at=a, ends_at=b) for n, a, b in sorted(set(intervals))]
    return (
        [BellSchedule(id="lks-observed", name="Время пар из загруженного расписания", pairs=pairs)]
        if pairs
        else []
    )


class BellScheduleSource(Protocol):
    """Контракт источника подтверждённых интервалов пар."""

    async def fetch_bells(self) -> BellScheduleResult:
        """Получить время пар из опубликованных данных."""
        ...


class LksBellScheduleSource:
    """Источник времени пар из снимков Т2 в БД ЛКС."""

    def __init__(self, repository: ScheduleRepository) -> None:
        """Принять репозиторий общего пула БД ЛКС."""
        self._repository = repository

    async def fetch_bells(self) -> BellScheduleResult:
        """Преобразовать подтверждённые минуты от полуночи в время HH:MM."""
        try:
            async with asyncio.timeout(settings.schedule_source_timeout_seconds):
                rows, publication = await self._repository.read_bell_pairs()
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("bell_schedule_source_failed", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "БД ЛКС недоступна") from exc
        intervals = []
        for number, start, end in rows:
            if number is None:
                # Событие без привязки к номеру пары не задаёт звонковый интервал.
                continue
            if not 1 <= number <= 10 or start is None or end is None or not 0 <= start < end < 1440:
                logger.warning(
                    "bell_schedule_invalid_interval_skipped",
                    pair_number=number,
                    start_minutes=start,
                    end_minutes=end,
                )
                continue
            intervals.append(
                (number, f"{start // 60:02d}:{start % 60:02d}", f"{end // 60:02d}:{end % 60:02d}")
            )
        return BellScheduleResult(catalog_from_intervals(intervals), publication)


class BellScheduleService:
    """Кэш времени пар с общей инвалидацией Т3 после публикации снимков Т2."""

    def __init__(self, source: BellScheduleSource, redis: Redis, *, scope: str) -> None:
        """Принять источник и общий Redis из жизненного цикла приложения."""
        self._source = source
        self._redis = redis
        self._cache = ScheduleCache(redis)
        self._key = "schedule:v1:bell:" + hashlib.sha256(scope.encode()).hexdigest()

    async def read(self, *, breaker: ScheduleCircuitBreaker | None = None) -> BellScheduleResult:
        """Прочитать проверенный кэш либо источник, не скрывая недоступность под пустым списком."""
        revision = await self._cache.get_revision()
        if revision is not None:
            try:
                raw = await self._redis.get(self._key)
                if raw:
                    cached = json.loads(raw)
                    if cached["revision"] == revision:
                        schedules = _CATALOG.validate_python(cached["schedules"])
                        publication = cached.get("data_as_of")
                        return BellScheduleResult(
                            schedules, datetime.fromisoformat(publication) if publication else None
                        )
            except (RedisError, ValueError, KeyError, TypeError) as exc:
                logger.warning("bell_schedule_cache_read_failed", error_type=type(exc).__name__)

        async def fetch_source() -> BellScheduleResult:
            """Передать сбой подключения circuit breaker при чтении времени пар."""
            try:
                return await self._source.fetch_bells()
            except ApiError as exc:
                if exc.status_code == 503 and exc.code == "schedule_source_unavailable":
                    raise ConnectionError("Источник времени пар недоступен") from exc
                raise

        try:
            result = (
                await breaker.read(fetch_source) if breaker is not None else await self._source.fetch_bells()
            )
        except (*SOURCE_UNAVAILABLE_ERRORS, ApiError) as exc:
            if isinstance(exc, ApiError) and exc.code != "schedule_source_unavailable":
                raise
            try:
                saved = await self._redis.get("snapshot:" + self._key)
                if saved:
                    payload = json.loads(saved)
                    schedules = _CATALOG.validate_python(payload["schedules"])
                    publication = payload.get("data_as_of")
                    return BellScheduleResult(
                        schedules, datetime.fromisoformat(publication) if publication else None, True
                    )
            except (RedisError, ValueError, KeyError, TypeError):
                logger.warning("bell_schedule_backup_unavailable")
            if isinstance(exc, ApiError):
                raise
            raise ApiError(503, "schedule_source_unavailable", "Источник времени пар недоступен") from exc

        if revision is not None:
            payload = json.dumps(
                {
                    "revision": revision,
                    "schedules": [s.model_dump(mode="json") for s in result.schedules],
                    "data_as_of": result.data_as_of.isoformat() if result.data_as_of else None,
                },
                ensure_ascii=False,
            )
            try:
                await self._redis.eval(
                    _STORE,
                    3,
                    self._key,
                    SCHEDULE_CACHE_REVISION_KEY,
                    "snapshot:" + self._key,
                    revision,
                    payload,
                    str(settings.schedule_cache_ttl_seconds),
                    str(settings.schedule_snapshot_ttl_seconds),
                )
            except RedisError as exc:
                logger.warning("bell_schedule_cache_write_failed", error_type=type(exc).__name__)
        return result
