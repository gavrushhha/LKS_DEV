"""Тесты паузы и восстановления чтения расписания."""

import asyncio
from unittest.mock import ANY, AsyncMock

import pytest

from app.schemas.schedule import ScheduleList
from app.services import schedule_circuit_breaker
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker, ScheduleCircuitOpen


async def test_source_timeout_opens_circuit_until_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зависшее чтение прерывается по таймауту, а после паузы источник снова доступен."""
    now = 100.0
    calls = 0
    available = asyncio.Event()
    schedule = ScheduleList()
    status_store = AsyncMock()
    breaker = ScheduleCircuitBreaker(status_store=status_store)
    monkeypatch.setattr(schedule_circuit_breaker.settings, "tandem_statement_timeout_ms", 1)
    monkeypatch.setattr(schedule_circuit_breaker, "monotonic", lambda: now)

    async def read_source() -> ScheduleList:
        nonlocal calls
        calls += 1
        await available.wait()
        return schedule

    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await breaker.read(read_source)

    status_store.record_attempt.assert_awaited_once()
    status_store.record_failure.assert_awaited_once_with(ANY, "Тайм-аут чтения Тандема")
    status_store.record_success.assert_not_awaited()

    available.set()
    now += 29
    with pytest.raises(ScheduleCircuitOpen):
        await breaker.read(read_source)
    assert calls == 1
    status_store.record_attempt.assert_awaited_once()
    status_store.record_failure.assert_awaited_once_with(ANY, "Тайм-аут чтения Тандема")
    status_store.record_success.assert_not_awaited()

    now += 1
    assert await breaker.read(read_source) == schedule
    status_store.record_success.assert_awaited_once()

    assert await breaker.read(read_source) == schedule
    assert calls == 3
    assert status_store.record_attempt.await_count == 3
    assert status_store.record_success.await_count == 2
    status_store.record_failure.assert_awaited_once_with(ANY, "Тайм-аут чтения Тандема")
