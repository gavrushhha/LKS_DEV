"""Независимость доставки от диагностики очереди."""

import asyncio
import logging
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import tandem_worker


@pytest.mark.parametrize("failure", [True, False])
async def test_once_does_not_wait_for_queue_statistics(monkeypatch, failure) -> None:
    """Завершить доставку без чтения зависшего или отказавшего агрегата."""

    async def aggregate(*args):
        if failure:
            raise ConnectionError
        await asyncio.Event().wait()

    engine = AsyncMock()
    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.execute = AsyncMock(side_effect=aggregate)
    deliver = AsyncMock(return_value="idle")
    monkeypatch.setattr(tandem_worker, "create_lks_engine", lambda _: engine)
    monkeypatch.setattr(tandem_worker, "async_sessionmaker", lambda _: sessions)
    monkeypatch.setattr(tandem_worker, "validate_lks_write_dsn", lambda _: "synthetic")
    monkeypatch.setattr(tandem_worker, "TandemBusClient", MagicMock())
    monkeypatch.setattr(tandem_worker, "deliver_one", deliver)
    async with asyncio.timeout(2):
        assert await tandem_worker.run(once=True, probe=None) == 0
    deliver.assert_awaited_once()
    session.execute.assert_not_called()
    engine.dispose.assert_awaited_once()


def test_status_reports_counts_at_warning(monkeypatch) -> None:
    """Сохранить вывод итогов без повторов при фоновом уровне WARNING."""
    monkeypatch.setattr(sys, "argv", ["tandem_worker", "--status"])
    monkeypatch.setattr(tandem_worker.get_settings(), "log_level", "WARNING")
    monkeypatch.setattr(tandem_worker, "validate_lks_write_dsn", lambda _: "synthetic")
    monkeypatch.setattr(tandem_worker, "create_lks_engine", lambda _: AsyncMock())
    sessions = MagicMock()
    totals, errors = MagicMock(), MagicMock()
    summary = {"source_table": "synthetic", "pending": 2, "delivered": 1, "retry": 0}
    totals.mappings.return_value = [summary]
    errors.mappings.return_value = []
    sessions.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=[totals, errors])
    monkeypatch.setattr(tandem_worker, "async_sessionmaker", lambda _: sessions)
    configure = MagicMock()
    logger = MagicMock()
    monkeypatch.setattr(tandem_worker, "configure_logging", configure)
    monkeypatch.setattr(tandem_worker, "logger", logger)
    monkeypatch.setattr(logging.getLogger("httpx"), "setLevel", MagicMock())
    assert tandem_worker.main() == 0
    configure.assert_called_once_with("INFO")
    logger.info.assert_called_once_with("tandem_outbox_table", **summary)
