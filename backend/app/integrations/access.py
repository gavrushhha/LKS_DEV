"""Клиент ресурсных прав с краткосрочным общим кэшем."""

import asyncio
import json
from hashlib import sha256
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import ApiError
from app.core.logging import get_logger

logger = get_logger(__name__)
ACCESS_CACHE_TTL_SECONDS = 60


class AccessProvider(Protocol):
    """Источник серверных решений о доступе."""

    async def has_access(self, user_id: str, resource: str, resource_id: str, action: str) -> bool:
        """Получить решение о действии пользователя над ресурсом."""
        ...


class AccessClient:
    """Кэш решений, изолированный по источнику правил и среде."""

    def __init__(
        self,
        provider: AccessProvider | None = None,
        redis: Redis | None = None,
        *,
        namespace: str = "unconfigured",
    ) -> None:
        """Принять общий Redis и заменяемый источник решений."""
        self._provider = provider
        self._redis = redis
        self._namespace = namespace

    async def has_access(
        self, user_id: str, resource: str, resource_id: str, action: str, *, fresh: bool = False
    ) -> bool:
        """Проверить право; для обязательной актуальной проверки запросить источник напрямую."""
        if self._provider is None:
            raise ApiError(503, "access_unavailable", "Проверка прав не настроена")
        identity = json.dumps([self._namespace, user_id, resource, resource_id, action], ensure_ascii=False)
        key = "access:decision:v1:" + sha256(identity.encode()).hexdigest()
        if self._redis is not None and not fresh:
            try:
                async with asyncio.timeout(0.6):
                    cached = await self._redis.get(key)
                if cached in ("true", b"true"):
                    return True
                if cached in ("false", b"false"):
                    return False
            except (RedisError, OSError, TimeoutError) as exc:
                logger.warning("access_cache_read_failed", error_type=type(exc).__name__)
        try:
            async with asyncio.timeout(2):
                allowed = await self._provider.has_access(user_id, resource, resource_id, action)
        except (ApiError, asyncio.CancelledError):
            raise
        except Exception as exc:
            logger.warning("access_provider_failed", error_type=type(exc).__name__)
            raise ApiError(503, "access_unavailable", "Проверка прав недоступна") from exc
        if type(allowed) is not bool:
            raise ApiError(503, "access_unavailable", "Не получено решение о доступе")
        if self._redis is not None:
            try:
                async with asyncio.timeout(0.6):
                    await self._redis.set(key, "true" if allowed else "false", ex=ACCESS_CACHE_TTL_SECONDS)
            except (RedisError, OSError, TimeoutError) as exc:
                logger.warning("access_cache_write_failed", error_type=type(exc).__name__)
        return allowed
