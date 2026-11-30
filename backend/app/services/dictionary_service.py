"""Справочники: проверенный кэш → репозиторий → обновление кэша."""

import asyncio
from typing import Protocol

from pydantic import TypeAdapter, ValidationError
from redis.exceptions import RedisError

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.repositories.dictionary_repository import DictionaryRepository
from app.schemas.dictionaries import DictionaryItem, DictionaryKind

logger = get_logger(__name__)
_adapter = TypeAdapter(list[DictionaryItem])


class DictionaryCache(Protocol):
    """Контракт хранилища JSON справочников."""

    async def read(self, key: str) -> str | None:
        """Прочитать сохранённое значение."""
        ...

    async def write(self, key: str, payload: str, ttl: int) -> None:
        """Сохранить значение на заданное число секунд."""
        ...


class DictionaryService:
    """Получение проверенных справочников с восстановлением после сбоев кэша."""

    def __init__(
        self,
        repository: DictionaryRepository,
        cache: DictionaryCache,
        ttl: int,
        *,
        cache_prefix: str = "dictionaries:v2:tandem",
        source_system: str | None = None,
    ) -> None:
        """Принять источник, кэш и область ключей без открытия подключений."""
        if not 1 <= ttl <= 60:
            raise ValueError("TTL справочников должен быть от 1 до 60 секунд")
        self._repository = repository
        self._cache = cache
        self._ttl = ttl
        self._cache_prefix = cache_prefix
        self._source_system = source_system
        self._locks: dict[DictionaryKind, asyncio.Lock] = {}

    def _validate(self, items: list[DictionaryItem]) -> list[DictionaryItem]:
        if self._source_system is not None and any(
            item.source_system != self._source_system for item in items
        ):
            raise ValueError("Справочник получен из другого источника")
        return items

    async def _read_cached(self, kind: DictionaryKind, key: str) -> list[DictionaryItem] | None:
        try:
            cached = await self._cache.read(key)
            if cached is not None:
                items = self._validate(_adapter.validate_json(cached))
                logger.info("dictionary_cache_hit", dictionary=kind, records=len(items))
                return items
        except (RedisError, ValueError) as exc:
            logger.warning("dictionary_cache_read_failed", dictionary=kind, error_type=type(exc).__name__)
        return None

    async def list_items(self, kind: DictionaryKind) -> list[DictionaryItem]:
        """Прочитать кэш либо источник, защищая БД от параллельных cache miss."""
        key = f"{self._cache_prefix}:{kind}"
        cached_items = await self._read_cached(kind, key)
        if cached_items is not None:
            return cached_items

        lock = self._locks.setdefault(kind, asyncio.Lock())
        async with lock:
            # Повторно проверяем кэш: другой запрос мог уже обновить его за время ожидания.
            cached_items = await self._read_cached(kind, key)
            if cached_items is not None:
                return cached_items

            # Ошибка источника не является ошибкой кэша и должна дойти до вызывающего кода.
            logger.info("dictionary_cache_miss", dictionary=kind)
            try:
                items = self._validate(_adapter.validate_python(await self._repository.list_items(kind)))
            except (ValidationError, ValueError) as exc:
                logger.warning(
                    "dictionary_source_data_invalid", dictionary=kind, error_type=type(exc).__name__
                )
                raise ApiError(503, "schedule_source_unavailable", "Некорректные данные справочника") from exc
            payload = _adapter.dump_json(items).decode("utf-8")
            try:
                await self._cache.write(key, payload, self._ttl)
            except RedisError as exc:
                logger.warning(
                    "dictionary_cache_write_failed", dictionary=kind, error_type=type(exc).__name__
                )
            logger.info("dictionary_source_read", dictionary=kind, records=len(items))
            return items
