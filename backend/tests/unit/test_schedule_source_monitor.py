"""Порог деградации расписания, восстановление и классификация отказов."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from app.core.config import settings
from app.models.outbox import ScheduleSourceState
from app.services.schedule_source_monitor import ScheduleSourceMonitor, _apply_observation


async def test_monitor_emits_once_then_rearms_after_recovery(monkeypatch):
    """Проверить границу порога, устаревший результат, дедупликацию и восстановление."""
    monkeypatch.setattr(settings, "schedule_degraded_after_seconds", 30)
    state = ScheduleSourceState(source="tandem", notified=False)
    session = MagicMock()
    start = datetime(2026, 1, 1, tzinfo=UTC)

    async def record(seconds, error="unavailable"):
        when = start + timedelta(seconds=seconds)
        await _apply_observation(session, state, when, when, when, error)

    await record(0)
    await record(30)
    session.add_all.assert_not_called()
    await record(31, "timeout")
    await record(29, None)
    await record(32)
    session.add_all.assert_called_once()
    event = session.add_all.call_args.args[0][0]
    assert event.event_type == "schedule.source.degraded"
    assert event.subject == "tandem"
    assert event.data == {"error": "timeout", "duration": 31, "stale_since": start.isoformat()}
    await record(33, None)
    assert state.stale_since is None and not state.notified
    await record(34)
    await record(65)
    assert session.add_all.call_count == 2
    assert session.add_all.call_args.args[0][0].id != event.id


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ConnectionError, "unavailable"),
        (asyncpg.CrashShutdownError, "unavailable"),
        (TimeoutError, "timeout"),
        (ValueError, None),
        (asyncio.CancelledError, None),
    ],
)
@pytest.mark.parametrize("operation", ["connect", "fetch"])
async def test_monitor_limits_observation_to_source_transport(error, code, operation):
    """Исключить ошибки входа и отмену, не записывать текст исключения."""
    client = AsyncMock()
    getattr(client, operation).side_effect = error("sensitive")
    monitor = ScheduleSourceMonitor(client, MagicMock())
    since = datetime.now(UTC) - timedelta(minutes=2)
    state = ScheduleSourceState(source="tandem", stale_since=since, notified=True)
    session = MagicMock()

    async def record(error_code, started_at):
        await _apply_observation(session, state, monitor._attempt, started_at, datetime.now(UTC), error_code)

    monitor._record = AsyncMock(side_effect=record)
    with pytest.raises(error):
        if operation == "connect":
            await monitor.connect()
        else:
            await monitor.fetch("SELECT 1")
    if code is None:
        monitor._record.assert_not_called()
    else:
        await monitor.completed()
        assert state.stale_since == since and state.notified
        session.add_all.assert_not_called()
        monitor._record.assert_awaited_once()
        assert monitor._record.await_args.args[0] == code
        assert "sensitive" not in str(monitor._record.await_args)
