"""Чтение последней публикации звонковых сеток и двух её копий в Redis."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, model_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.schedule_snapshot import BellCatalog
from app.schemas.schedule import BellSchedule
from app.services.schedule_circuit_breaker import SOURCE_UNAVAILABLE_ERRORS, ScheduleCircuitBreaker

logger = get_logger(__name__)
_STORE = """
local revision = redis.call('GET', KEYS[1])
if revision and revision ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
if tonumber(ARGV[4]) > 0 then
    redis.call('SET', KEYS[3], ARGV[2], 'EX', ARGV[4])
else
    redis.call('DEL', KEYS[3])
end
return 1
"""


class BellScheduleResult(BaseModel):
    """Проверенная версия каталога и состояние его синхронизации."""

    revision: UUID
    schedules: list[BellSchedule]
    data_as_of: AwareDatetime
    is_stale: bool

    @model_validator(mode="after")
    def validate_catalog(self) -> "BellScheduleResult":
        """Проверить уникальность и числовой порядок идентификаторов сеток."""
        ids = [int(item.id) for item in self.schedules]
        if ids != sorted(set(ids)):
            raise ValueError("Некорректный порядок сеток звонков")
        return self

    @classmethod
    def from_catalog(cls, row: BellCatalog) -> "BellScheduleResult":
        """Отличить успешную пустую публикацию от отсутствия данных."""
        if row.published_at is None:
            raise ApiError(503, "schedule_snapshot_missing", "Нет публикации звонковых сеток")
        return cls.model_validate(
            {
                "revision": row.revision,
                "schedules": row.schedules,
                "data_as_of": row.published_at,
                "is_stale": row.failed,
            },
            strict=True,
        )


class BellScheduleSource(Protocol):
    """Контракт локальной публикации."""

    async def fetch_bells(self) -> BellScheduleResult:
        """Получить все активные сетки одной версии."""
        ...

    async def confirm_bells(self, cached: BellScheduleResult) -> BellScheduleResult:
        """Сверить состояние синхронизации перед выдачей кэшированного каталога."""
        ...


class LksBellScheduleSource:
    """Чтение звонков из БД ЛКС независимо от снимков занятий."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Принять фабрику сессий локальной БД."""
        self._sessions = sessions

    async def confirm_bells(self, cached: BellScheduleResult) -> BellScheduleResult:
        """Проверить только метаданные БД, в том числе после восстановления Redis."""
        try:
            async with asyncio.timeout(settings.schedule_source_timeout_seconds), self._sessions() as db:
                status = (
                    await db.execute(
                        select(BellCatalog.revision, BellCatalog.published_at, BellCatalog.failed).where(
                            BellCatalog.id == 1
                        )
                    )
                ).one_or_none()
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("bell_schedule_status_failed", error_type=type(exc).__name__)
            raise ConnectionError("Статус звонковых сеток недоступен") from exc
        if status is None or status.published_at is None:
            raise ApiError(503, "schedule_snapshot_missing", "Нет публикации звонковых сеток")
        if status.revision != cached.revision or status.published_at != cached.data_as_of:
            return await self.fetch_bells()
        cached.is_stale = status.failed
        return cached

    async def fetch_bells(self) -> BellScheduleResult:
        """Прочитать целую публикацию с отметкой последнего обновления."""
        try:
            async with asyncio.timeout(settings.schedule_source_timeout_seconds), self._sessions() as db:
                row = await db.get(BellCatalog, 1)
                if row is None:
                    raise ApiError(503, "schedule_snapshot_missing", "Нет публикации звонковых сеток")
                return BellScheduleResult.from_catalog(row)
        except (SQLAlchemyError, OSError, ValueError) as exc:
            logger.warning("bell_schedule_source_failed", error_type=type(exc).__name__)
            raise ConnectionError("Нет доступа к каталогу звонков") from exc


class BellCache:
    """Кэш и резерв одной версии каталога в пределах отдельной БД ЛКС."""

    def __init__(self, redis: Redis, *, scope: str | None = None) -> None:
        """Разделить ключи по базе и схеме без раскрытия строки подключения."""
        self.redis = redis
        if scope is None:
            url = make_url(settings.lks_db_dsn.get_secret_value())
            scope = f"{url.host}:{url.port or 5432}/{url.database}:education"
        self.key = "schedule:v2:bell:" + hashlib.sha256(scope.encode()).hexdigest()
        self.backup = "snapshot:" + self.key
        self.revision = "revision:" + self.key

    async def invalidate(self, revision: UUID) -> None:
        """Закрыть старое поколение перед фиксацией новой версии в БД."""
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(self.revision, str(revision))
            pipe.delete(self.key, self.backup)
            await pipe.execute()

    @staticmethod
    def _remaining(result: BellScheduleResult) -> int:
        ttl = min(settings.schedule_snapshot_ttl_seconds, 48 * 3600)
        return int((result.data_as_of + timedelta(seconds=ttl) - datetime.now(UTC)).total_seconds())

    async def save(self, result: BellScheduleResult) -> None:
        """Не позволять запоздавшему чтению перезаписать более новую публикацию."""
        try:
            await self.redis.eval(
                _STORE,
                3,
                self.revision,
                self.key,
                self.backup,
                str(result.revision),
                result.model_dump_json(),
                str(settings.schedule_cache_ttl_seconds),
                str(self._remaining(result)),
            )
        except RedisError as exc:
            logger.warning("bell_schedule_cache_write_failed", error_type=type(exc).__name__)

    async def load(self, *, backup: bool = False) -> BellScheduleResult | None:
        """Проверить принадлежность копии текущему поколению и возраст резерва."""
        try:
            revision, raw = await self.redis.mget(self.revision, self.backup if backup else self.key)
            if raw and revision:
                result = BellScheduleResult.model_validate_json(raw, strict=True)
                if isinstance(revision, bytes):
                    revision = revision.decode("ascii")
                if str(result.revision) == revision and (not backup or self._remaining(result) > 0):
                    return result
        except (RedisError, ValueError, TypeError) as exc:
            logger.warning("bell_schedule_cache_read_failed", error_type=type(exc).__name__)
        return None


class BellScheduleService:
    """Чтение звонков с резервом при сбое локальной БД."""

    def __init__(self, source: BellScheduleSource, redis: Redis, *, scope: str | None = None) -> None:
        """Принять источник и общий Redis из жизненного цикла приложения."""
        self._source = source
        self.cache = BellCache(redis, scope=scope)
        self._breaker = ScheduleCircuitBreaker()

    async def read(self, bell_schedule_id: str | None = None) -> BellScheduleResult:
        """Применить фильтр к выбранной общей версии, включая резервную копию."""
        cached = await self.cache.load()

        async def current() -> BellScheduleResult:
            if cached is not None:
                return await self._source.confirm_bells(cached)
            return await self._source.fetch_bells()

        try:
            result = await self._breaker.read(current)
        except SOURCE_UNAVAILABLE_ERRORS as exc:
            backup = await self.cache.load(backup=True)
            if backup is None:
                raise ApiError(503, "schedule_source_unavailable", "Нет доступной копии звонков") from exc
            logger.warning("bell_schedule_backup_used", error_type=type(exc).__name__)
            result = backup
            result.is_stale = True
        else:
            if result is not cached:
                await self.cache.save(result)
        if datetime.now(UTC) - result.data_as_of > timedelta(hours=24):
            result.is_stale = True
        if bell_schedule_id is not None:
            result = result.model_copy(
                update={"schedules": [item for item in result.schedules if item.id == bell_schedule_id]}
            )
        return result
