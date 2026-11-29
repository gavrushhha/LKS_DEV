"""Тесты паузы и восстановления чтения расписания."""

import asyncio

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
    breaker = ScheduleCircuitBreaker()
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

    available.set()
    now += 29
    with pytest.raises(ScheduleCircuitOpen):
        await breaker.read(read_source)
    assert calls == 1

    now += 1
    assert await breaker.read(read_source) == schedule
    assert await breaker.read(read_source) == schedule
    assert calls == 3
