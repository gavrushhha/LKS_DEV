"""Доступ к Redis для справочников."""

from __future__ import annotations

import hashlib

from redis.asyncio import Redis
from sqlalchemy.engine import make_url

from app.schemas.dictionaries import DictionaryKind, DictionarySearch


def dictionary_cache_prefix(dsn: str, schema: str) -> str:
    """Отделить реальные данные конкретной БД от старых заглушек и других окружений."""
    identity = f"{make_url(dsn).render_as_string(hide_password=True)}:{schema}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return f"dictionaries:v3:tandem:{digest}"


def dictionary_search_key(prefix: str, kind: DictionaryKind, search: DictionarySearch) -> str:
    """Разделить поиски в общей для разрешённых ролей области каталога."""
    digest = hashlib.sha256(search.q.encode("utf-8")).hexdigest()
    return f"{prefix}:catalog:{kind}:{search.limit}:{digest}"


class RedisDictionaryCache:
    """Чтение и запись справочников через общий клиент Redis."""

    def __init__(self, redis: Redis) -> None:
        """Принять клиент, закрываемый жизненным циклом приложения."""
        self._redis = redis

    async def read(self, key: str) -> str | None:
        """Прочитать JSON в режиме Redis с байтами или строками."""
        value = await self._redis.get(key)
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode("utf-8")
        if isinstance(value, str):
            return value
        raise ValueError("Некорректное значение кэша справочника")

    async def write(self, key: str, payload: str, ttl: int) -> None:
        """Сохранить JSON с ограниченным сроком хранения."""
        await self._redis.set(key, payload, ex=ttl)
