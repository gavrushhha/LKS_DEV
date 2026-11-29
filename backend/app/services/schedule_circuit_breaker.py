"""Временная приостановка чтения расписания при сбое Тандема."""

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

import asyncpg  # type: ignore[import-untyped]

from app.core.config import settings
from app.schemas.schedule import ScheduleList

RECOVERY_DELAY_SECONDS = 30
SOURCE_UNAVAILABLE_ERRORS = (
    ConnectionError,
    TimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
    asyncpg.QueryCanceledError,
)


class ScheduleCircuitOpen(ConnectionError):
    """Чтение источника временно приостановлено после сбоя."""


class ScheduleCircuitBreaker:
    """Управляет паузой и пробным чтением после сбоя Тандема."""

    def __init__(self) -> None:
        self._retry_at: float | None = None
        self._probe_in_progress = False

    async def read(
        self,
        read_source: Callable[[], Awaitable[ScheduleList]],
    ) -> ScheduleList:
        """Читает источник, если он доступен или пришло время пробной попытки."""
        is_probe = self._retry_at is not None

        if self._retry_at is not None:
            if monotonic() < self._retry_at or self._probe_in_progress:
                raise ScheduleCircuitOpen("Чтение Тандема временно приостановлено")
            self._probe_in_progress = True

        try:
            timeout_seconds = settings.tandem_statement_timeout_ms / 1000
            async with asyncio.timeout(timeout_seconds):
                schedule = await read_source()
        except SOURCE_UNAVAILABLE_ERRORS:
            if is_probe or self._retry_at is None:
                self._retry_at = monotonic() + RECOVERY_DELAY_SECONDS
            raise
        else:
            if is_probe:
                self._retry_at = None
            return schedule
        finally:
            if is_probe:
                self._probe_in_progress = False
