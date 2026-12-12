"""Пул соединений с репликой БД Тандема (только чтение)."""

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Lock
from time import monotonic
from typing import Any

import asyncpg  # type: ignore[import-untyped]

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)
_budget_lock = Lock()
_requests: deque[float] = deque()
_requests_total = 0


def request_metrics() -> dict[str, int]:
    """Возвращает количество разрешённых запросов текущего процесса."""
    with _budget_lock:
        return {"tandem_requests_total": _requests_total}


async def _wait_for_capacity() -> None:
    """Ожидает свободную квоту до получения соединения."""
    budget = min(settings.tandem_budget_rpm, 60)
    if budget < 1:
        raise ValueError("Бюджет запросов должен быть положительным")
    while True:
        with _budget_lock:
            now = monotonic()
            while _requests and _requests[0] <= now - 60:
                _requests.popleft()
            if len(_requests) < budget:
                return
            delay = max(0.001, 60 - (now - _requests[0]))
        await asyncio.sleep(delay)


def _try_reserve_request() -> bool:
    """Атомарно занимает доступное место в бюджете."""
    global _requests_total
    with _budget_lock:
        now = monotonic()
        while _requests and _requests[0] <= now - 60:
            _requests.popleft()
        if len(_requests) >= min(settings.tandem_budget_rpm, 60):
            return False
        _requests.append(now)
        _requests_total += 1
        return True


class TandemClient:
    """Пул соединений с БД Тандема только для чтения."""

    # Требования (ТЗ, 2.2):
    # * отдельный пользователь БД только с правами SELECT;
    # * пул не более TANDEM_POOL_MAX соединений;
    # * statement_timeout = TANDEM_STATEMENT_TIMEOUT_MS;
    # * бюджет запросов не более TANDEM_BUDGET_RPM в минуту (учёт в метрике).

    def __init__(self) -> None:
        self._pool: Any | None = None
        self._lifecycle_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Создать отдельный пул для чтения данных источника."""
        async with self._lifecycle_lock:
            if self._pool is None:
                await self._open_pool()

    async def _open_pool(self) -> None:
        """Проверить настройки и создать пул под блокировкой жизненного цикла."""
        dsn = settings.tandem_db_dsn.get_secret_value()
        if not dsn:
            raise ValueError("TANDEM_DB_DSN не задан")
        # В конфиге используется SQLAlchemy-формат DSN; asyncpg принимает только схему postgresql://.
        if dsn.startswith("postgresql+asyncpg://"):
            dsn = "postgresql://" + dsn.removeprefix("postgresql+asyncpg://")
        if not 0 <= settings.tandem_pool_min <= settings.tandem_pool_max <= 10:
            raise ValueError("Размер пула Тандема должен быть от 0 до 10")
        if settings.tandem_pool_max < 1 or not 0 < settings.tandem_statement_timeout_ms <= 5000:
            raise ValueError("Некорректные настройки пула или таймаута")
        self._pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=settings.tandem_pool_min,
            max_size=settings.tandem_pool_max,
            timeout=2,
            server_settings={
                "default_transaction_read_only": "on",
                "default_transaction_isolation": "read committed",
                "statement_timeout": str(settings.tandem_statement_timeout_ms),
            },
        )

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Выполнить запрос в транзакции только для чтения."""
        if self._pool is None:
            raise RuntimeError("Пул Тандема не подключён")
        while True:
            await _wait_for_capacity()
            async with self._pool.acquire(timeout=2) as connection:
                if not _try_reserve_request():
                    continue
                async with connection.transaction(isolation="read_committed", readonly=True):
                    rows = await connection.fetch(
                        query, *args, timeout=settings.tandem_statement_timeout_ms / 1000
                    )
                return [dict(row) for row in rows]

    @asynccontextmanager
    async def read_snapshot(self) -> AsyncIterator["TandemReadSnapshot"]:
        """Удержать единый read-only снимок для согласованного импорта нескольких связанных выборок."""
        if self._pool is None:
            raise RuntimeError("Пул Тандема не подключён")
        async with self._pool.acquire(timeout=2) as connection:
            async with connection.transaction(isolation="repeatable_read", readonly=True):
                yield TandemReadSnapshot(connection)

    @property
    def mode(self) -> str:
        """Получить режим источника расписания."""
        return settings.tandem_mode

    async def close(self) -> None:
        """Закрыть пул соединений с Тандемом."""
        async with self._lifecycle_lock:
            if self._pool is not None:
                pool = self._pool
                await pool.close()
                self._pool = None


class TandemReadSnapshot:
    """Ограниченный транспорт внутри одной транзакции REPEATABLE READ READ ONLY."""

    def __init__(self, connection: Any) -> None:
        """Принять соединение из общего пула, не создавая нового клиента."""
        self._connection = connection

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Прочитать связанную выборку с общим бюджетом и исходным таймаутом."""
        while True:
            await _wait_for_capacity()
            if _try_reserve_request():
                rows = await self._connection.fetch(
                    query, *args, timeout=settings.tandem_statement_timeout_ms / 1000
                )
                return [dict(row) for row in rows]
