"""Тесты модуля tandem_client."""

import asyncio
from collections import deque
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from app.source.tandem.client import TandemClient


def test_request_metrics_available():
    from app.source.tandem.client import request_metrics

    assert request_metrics()["tandem_requests_total"] >= 0


async def test_budget_shared_and_waits(monkeypatch):
    from app.source.tandem import client as module

    monkeypatch.setattr(module, "_requests", deque())
    monkeypatch.setattr(module.settings, "tandem_budget_rpm", 1)
    clock = iter([0.0, 0.0, 61.0])
    monkeypatch.setattr(module, "monotonic", lambda: next(clock))
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    assert module._try_reserve_request()
    await module._wait_for_capacity()
    sleep.assert_awaited_once_with(60.0)


async def test_concurrent_connect_creates_only_one_pool(monkeypatch):
    from app.source.tandem import client as module

    pool = MagicMock()
    create_pool = AsyncMock(return_value=pool)
    monkeypatch.setattr(module.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(module.settings, "tandem_db_dsn", SecretStr("postgresql://example/test"))
    client = TandemClient()

    await asyncio.gather(client.connect(), client.connect())

    create_pool.assert_awaited_once()
    options = create_pool.await_args.kwargs
    assert options["timeout"] == 2
    assert options["max_size"] <= 10
    assert options["server_settings"]["default_transaction_read_only"] == "on"
    assert options["server_settings"]["default_transaction_isolation"] == "read committed"


async def test_failed_close_retains_pool_for_retry():
    pool = MagicMock()
    pool.close = AsyncMock(side_effect=[RuntimeError("close failed"), None])
    client = TandemClient()
    client._pool = pool

    with pytest.raises(RuntimeError, match="close failed"):
        await client.close()
    await client.close()

    assert pool.close.await_count == 2
    assert client._pool is None


async def test_fetch_requires_connection():
    with pytest.raises(RuntimeError, match="не подключён"):
        await TandemClient().fetch("SELECT 1")


async def test_fetch_waits_for_budget_before_acquiring_pool(monkeypatch):
    from app.source.tandem import client as module

    waiting = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_capacity():
        waiting.set()
        await release.wait()

    monkeypatch.setattr(module, "_wait_for_capacity", wait_for_capacity)
    client = TandemClient()
    client._pool = MagicMock()
    task = asyncio.create_task(client.fetch("SELECT 1"))
    await waiting.wait()
    client._pool.acquire.assert_not_called()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_fetch_uses_read_only_transaction_and_returns_dicts():
    connection = MagicMock()
    connection.fetch = AsyncMock(return_value=[{"id": 12}])
    transaction = connection.transaction.return_value
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    acquired = pool.acquire.return_value
    acquired.__aenter__ = AsyncMock(return_value=connection)
    acquired.__aexit__ = AsyncMock(return_value=False)
    client = TandemClient()
    client._pool = pool

    rows = await client.fetch("SELECT $1", 12)

    assert rows == [{"id": 12}]
    pool.acquire.assert_called_once_with(timeout=2)
    connection.transaction.assert_called_once_with(isolation="read_committed", readonly=True)
    connection.fetch.assert_awaited_once_with("SELECT $1", 12, timeout=5)
    transaction.__aexit__.assert_awaited_once()


async def test_connect_rejects_timeout_above_limit(monkeypatch):
    from app.source.tandem import client as module

    monkeypatch.setattr(module.settings, "tandem_db_dsn", SecretStr("postgresql://example/test"))
    monkeypatch.setattr(module.settings, "tandem_statement_timeout_ms", 5001)
    with pytest.raises(ValueError, match="таймаута"):
        await TandemClient().connect()


@pytest.mark.parametrize(
    ("raw_dsn", "expected_dsn"),
    [
        ("postgresql+asyncpg://user:pass@host:5432/db", "postgresql://user:pass@host:5432/db"),
        ("postgresql://user:pass@host:5432/db", "postgresql://user:pass@host:5432/db"),
    ],
)
async def test_connect_normalizes_asyncpg_dsn_scheme(monkeypatch, raw_dsn: str, expected_dsn: str) -> None:
    """Проверить нормализацию схемы postgresql+asyncpg:// для asyncpg.create_pool."""
    from app.source.tandem import client as module

    create_pool = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(module.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(module.settings, "tandem_db_dsn", SecretStr(raw_dsn))
    client = TandemClient()

    await client.connect()

    create_pool.assert_awaited_once()
    assert create_pool.await_args is not None
    assert create_pool.await_args.kwargs["dsn"] == expected_dsn
