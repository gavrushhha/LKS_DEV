"""Сессии БД ЛКС из общего пула приложения."""

from collections.abc import AsyncIterator
from typing import Annotated, Any, cast

from fastapi import Depends, Request
from sqlalchemy import Dialect, event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

from app.core.errors import ApiError


def create_lks_engine(dsn: str) -> AsyncEngine:
    engine = create_async_engine(dsn, pool_pre_ping=True, hide_parameters=True)

    @event.listens_for(engine.sync_engine, "do_connect")
    def connect(
        dialect: Dialect, record: ConnectionPoolEntry, args: list[Any], params: dict[str, Any]
    ) -> Any:
        try:
            return dialect.connect(*args, **params)
        except OSError as exc:
            raise ConnectionError("PostgreSQL connection failed") from exc
        except ExceptionGroup as exc:
            # asyncio can report one failure per address with all_errors=True.
            _, other_errors = exc.split(OSError)
            if other_errors is not None:
                raise
            raise ConnectionError("PostgreSQL connection failed") from exc

    return engine


async def get_lks_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Открыть сессию общего пула и закрыть её после запроса."""
    factory = getattr(request.app.state, "db_sessions", None)
    if factory is None:
        raise ApiError(503, "schedule_source_unavailable", "База данных ЛКС не подключена")
    sessions = cast(async_sessionmaker[AsyncSession], factory)
    try:
        async with sessions() as session:
            yield session
    except (ConnectionError, TimeoutError, PoolTimeout) as exc:
        raise ApiError(503, "schedule_source_unavailable", "База данных ЛКС недоступна") from exc
    except DBAPIError as exc:
        state = getattr(exc.orig, "sqlstate", "") or ""
        if (
            exc.connection_invalidated
            or state.startswith("08")
            or state in {"53300", "57P01", "57P02", "57P03"}
        ):
            raise ApiError(503, "schedule_source_unavailable", "База данных ЛКС недоступна") from exc
        raise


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
