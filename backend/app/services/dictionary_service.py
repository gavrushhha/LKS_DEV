"""Справочники: проверенный кэш → репозиторий → обновление кэша."""

import asyncio
from typing import Protocol
from weakref import WeakValueDictionary

from pydantic import ValidationError
from redis.exceptions import RedisError

from app.core.dictionary_cache import dictionary_search_key
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.repositories.dictionary_repository import DictionaryRepository
from app.schemas.dictionaries import DictionaryItem, DictionaryKind, DictionaryResult, DictionarySearch

logger = get_logger(__name__)
_Result = DictionaryResult[DictionaryItem]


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
        cache_prefix: str = "dictionaries:v3:tandem",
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
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _validate(self, result: _Result, limit: int) -> _Result:
        if len(result.items) > limit or (result.truncated and len(result.items) != limit):
            raise ValueError("Размер выборки не соответствует лимиту")
        if self._source_system is not None and any(
            item.source_system != self._source_system for item in result.items
        ):
            raise ValueError("Справочник получен из другого источника")
        return result

    async def _read_cached(self, kind: DictionaryKind, key: str, limit: int) -> _Result | None:
        try:
            cached = await self._cache.read(key)
            if cached is not None:
                return self._validate(_Result.model_validate_json(cached), limit)
        except (RedisError, ValueError) as exc:
            logger.warning("dictionary_cache_read_failed", dictionary=kind, error_type=type(exc).__name__)
        return None

    async def list_items(self, kind: DictionaryKind, search: DictionarySearch) -> _Result:
        """Прочитать кэш либо источник, защищая БД от одновременных запросов."""
        key = dictionary_search_key(self._cache_prefix, kind, search)
        cached = await self._read_cached(kind, key, search.limit)
        if cached is not None:
            return cached

        # Сильную ссылку держат только участники поиска по одному ключу, включая ожидающих.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = await self._read_cached(kind, key, search.limit)
            if cached is not None:
                return cached

            try:
                result = self._validate(await self._repository.list_items(kind, search), search.limit)
            except (ValidationError, ValueError) as exc:
                logger.warning(
                    "dictionary_source_data_invalid", dictionary=kind, error_type=type(exc).__name__
                )
                raise ApiError(503, "schedule_source_unavailable", "Некорректные данные справочника") from exc
            try:
                await self._cache.write(key, result.model_dump_json(), self._ttl)
            except RedisError as exc:
                logger.warning(
                    "dictionary_cache_write_failed", dictionary=kind, error_type=type(exc).__name__
                )
            return result
