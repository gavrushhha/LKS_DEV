"""Сессии БД ЛКС из общего пула приложения."""

from collections.abc import AsyncIterator
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ApiError


async def get_lks_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Открыть сессию общего пула и закрыть её после запроса."""
    factory = getattr(request.app.state, "db_sessions", None)
    if factory is None:
        raise ApiError(503, "schedule_source_unavailable", "База данных ЛКС не подключена")
    sessions = cast(async_sessionmaker[AsyncSession], factory)
    async with sessions() as session:
        yield session


LksSessionDep = Annotated[AsyncSession, Depends(get_lks_session)]


async def get_dictionary_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Открыть read-only сессию справочников Т2 с настроенной схемой."""
    factory = getattr(request.app.state, "dictionary_sessions", None)
    if factory is None:
        raise ApiError(503, "schedule_source_unavailable", "Источник справочников не подключён")
    sessions = cast(async_sessionmaker[AsyncSession], factory)
    async with sessions() as session:
        yield session


DictionarySessionDep = Annotated[AsyncSession, Depends(get_dictionary_session)]
