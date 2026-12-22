"""Краткосрочные курсоры для продолжения поиска доступных работ."""

import json
from hashlib import sha256
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import ApiError
from app.core.logging import get_logger

logger = get_logger(__name__)


def _key(token: str, user_id: str, role: str, status: str | None) -> str:
    scope = json.dumps([token, user_id, role, status]).encode()
    return "theses:cursor:" + sha256(scope).hexdigest()


def _unavailable() -> ApiError:
    return ApiError(503, "thesis_cursor_unavailable", "Хранилище курсоров недоступно")


class ThesisCursors:
    """Хранилище позиций без кэширования решений о доступе."""

    def __init__(self, redis: Redis | None) -> None:
        """Принять общий клиент Redis."""
        self._redis = redis

    async def save(self, position: UUID, user_id: str, role: str, status: str | None) -> str:
        """Сохранить позицию на 15 минут и выдать непрозрачный курсор."""
        if self._redis is None:
            raise _unavailable()
        token = "scan:" + uuid4().hex
        try:
            saved = await self._redis.set(_key(token, user_id, role, status), str(position), ex=900)
        except (RedisError, OSError) as exc:
            logger.warning("thesis_cursor_write_failed", error_type=type(exc).__name__)
            raise _unavailable() from exc
        if not saved:
            raise _unavailable()
        return token

    async def resolve(self, token: str, user_id: str, role: str, status: str | None) -> UUID:
        """Прочитать позицию только для исходного пользователя и фильтров."""
        if self._redis is None:
            raise _unavailable()
        try:
            position = await self._redis.get(_key(token, user_id, role, status))
            if position is None:
                raise ApiError(400, "invalid_cursor", "Курсор недействителен. Начните просмотр заново")
            return UUID(position.decode() if isinstance(position, bytes) else position)
        except (RedisError, OSError, ValueError) as exc:
            logger.warning("thesis_cursor_read_failed", error_type=type(exc).__name__)
            raise _unavailable() from exc


async def get_thesis_cursors(request: Request) -> ThesisCursors:
    """Получить хранилище на основе общего клиента приложения."""
    return ThesisCursors(getattr(request.app.state, "redis", None))


ThesisCursorsDep = Annotated[ThesisCursors, Depends(get_thesis_cursors)]
