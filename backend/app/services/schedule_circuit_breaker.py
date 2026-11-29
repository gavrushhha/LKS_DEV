"""Временная приостановка чтения расписания при сбое Тандема."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic

import asyncpg  # type: ignore[import-untyped]

from app.core.config import settings
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore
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

    def __init__(self, status_store: RedisScheduleSourceStatusStore | None = None) -> None:
        self._status_store = status_store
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
            if self._status_store is not None:
                await self._status_store.record_attempt(datetime.now(UTC))
            timeout_seconds = settings.tandem_statement_timeout_ms / 1000
            async with asyncio.timeout(timeout_seconds):
                schedule = await read_source()
        except SOURCE_UNAVAILABLE_ERRORS as exc:
            failed_at = datetime.now(UTC)
            if is_probe or self._retry_at is None:
                self._retry_at = monotonic() + RECOVERY_DELAY_SECONDS

            if self._status_store is not None:
                message = "Источник расписания недоступен"
                if isinstance(exc, TimeoutError):
                    message = "Тайм-аут чтения Тандема"
                await self._status_store.record_failure(failed_at, message)

            raise
        else:
            if is_probe:
                self._retry_at = None
            if self._status_store is not None:
                await self._status_store.record_success(datetime.now(UTC), data_as_of=schedule.data_as_of)
            return schedule
        finally:
            if is_probe:
                self._probe_in_progress = False
