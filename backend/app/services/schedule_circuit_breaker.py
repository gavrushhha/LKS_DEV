"""Временная приостановка чтения расписания при сбое Тандема."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol, TypeVar

import asyncpg  # type: ignore[import-untyped]

from app.core.config import settings
from app.core.http_metrics import breaker_open, source_reads
from app.core.logging import get_logger
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore


class _HasDataAsOf(Protocol):
    """Результат чтения источника с подтверждённым временем публикации."""

    @property
    def data_as_of(self) -> datetime | None: ...


T = TypeVar("T", bound=_HasDataAsOf)

logger = get_logger(__name__)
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
    """Управление паузой и пробным чтением после сбоя источника расписания."""

    def __init__(self, status_store: RedisScheduleSourceStatusStore | None = None) -> None:
        """Инициализировать circuit breaker с хранилищем статуса источника."""
        self._status_store = status_store
        self._retry_at: float | None = None
        self._probe_in_progress = False

    async def read(
        self,
        read_source: Callable[[], Awaitable[T]],
    ) -> T:
        """Прочитать источник, если он доступен или пришло время пробной попытки."""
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
            source_reads.labels("error").inc()
            failed_at = datetime.now(UTC)
            if is_probe or self._retry_at is None:
                self._retry_at = monotonic() + RECOVERY_DELAY_SECONDS
                breaker_open.set(1)
                logger.warning("schedule_circuit_breaker_opened", error_type=type(exc).__name__)

            if self._status_store is not None:
                message = "Источник расписания недоступен"
                if isinstance(exc, TimeoutError):
                    message = "Тайм-аут чтения Тандема"
                await self._status_store.record_failure(failed_at, message)

            raise
        else:
            source_reads.labels("success").inc()
            if is_probe:
                self._retry_at = None
                breaker_open.set(0)
            if self._status_store is not None:
                await self._status_store.record_success(datetime.now(UTC), data_as_of=schedule.data_as_of)
            return schedule
        finally:
            if is_probe:
                self._probe_in_progress = False
