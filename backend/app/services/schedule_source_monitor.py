"""Обнаружение длительного сбоя источника расписания при фоновой синхронизации."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.events.outbox import publish
from app.events.types import SCHEDULE_SOURCE_DEGRADED
from app.models.outbox import ScheduleSourceState
from app.source.tandem.client import TandemClient

logger = get_logger(__name__)


class ScheduleSourceMonitor:
    """Транспорт расписания с единственным сигналом на непрерывную серию сбоев."""

    def __init__(self, client: TandemClient, engine: AsyncEngine) -> None:
        self._client = client
        self._engine = engine
        self._attempt = datetime.now(UTC)
        self._failed = False

    async def connect(self) -> None:
        """Открыть пул источника под наблюдением."""
        async with self._observe():
            await self._client.connect()

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Учесть недоступность только при чтении Тандема."""
        async with self._observe():
            return await self._client.fetch(query, *args)

    @asynccontextmanager
    async def _observe(self) -> AsyncIterator[None]:
        started_at = datetime.now(UTC)
        try:
            yield
        except (
            OSError,
            asyncpg.PostgresConnectionError,
            asyncpg.CannotConnectNowError,
            asyncpg.TooManyConnectionsError,
            asyncpg.QueryCanceledError,
            asyncpg.AdminShutdownError,
            asyncpg.CrashShutdownError,
        ) as exc:
            self._failed = True
            code = "timeout" if isinstance(exc, (TimeoutError, asyncpg.QueryCanceledError)) else "unavailable"
            await self._record(code, started_at)
            raise

    async def completed(self) -> None:
        """Снять признак сбоя только после успешной серии чтений, включая личные снимки."""
        if not self._failed:
            await self._record(None, self._attempt)

    async def _record(self, error: str | None, started_at: datetime) -> None:
        try:
            async with AsyncSession(self._engine) as session, session.begin():
                state = await session.get(ScheduleSourceState, "tandem", with_for_update=True)
                if state is None:
                    raise RuntimeError("Отсутствует состояние источника расписания")
                await _apply_observation(session, state, self._attempt, started_at, datetime.now(UTC), error)
        except Exception as exc:
            # Сбой диагностики не должен затереть исходную ошибку или отменить публикацию снимка.
            logger.warning("schedule_observation_failed", error_type=type(exc).__name__)


async def _apply_observation(
    session: AsyncSession,
    state: ScheduleSourceState,
    attempt: datetime,
    started_at: datetime,
    now: datetime,
    error: str | None,
) -> None:
    if state.attempted_at is not None and attempt < state.attempted_at:
        return
    state.attempted_at = attempt
    if error is None:
        state.stale_since = None
        state.notified = False
        return
    if state.stale_since is None:
        state.stale_since = started_at
    elapsed = (now - state.stale_since).total_seconds()
    if state.notified or elapsed <= settings.schedule_degraded_after_seconds:
        return
    await publish(
        session,
        SCHEDULE_SOURCE_DEGRADED,
        state.source,
        {
            "error": error,
            "duration": int(elapsed),
            "stale_since": state.stale_since.isoformat(),
        },
    )
    state.notified = True
