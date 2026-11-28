"""Тесты паузы и восстановления чтения расписания."""

import pytest

from app.schemas.schedule import ScheduleList
from app.services import schedule_circuit_breaker
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker, ScheduleCircuitOpen


async def test_source_is_retried_after_recovery_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """После сбоя сервис выдерживает паузу и возобновляет чтение источника."""
    now = 100.0
    calls = 0
    schedule = ScheduleList()
    breaker = ScheduleCircuitBreaker()

    monkeypatch.setattr(schedule_circuit_breaker, "monotonic", lambda: now)

    async def read_source() -> ScheduleList:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("Тестовый источник недоступен")
        return schedule

    with pytest.raises(ConnectionError):
        await breaker.read(read_source)
    assert calls == 1

    now += 29
    with pytest.raises(ScheduleCircuitOpen):
        await breaker.read(read_source)
    assert calls == 1

    now += 1
    assert await breaker.read(read_source) == schedule
    assert calls == 2

    assert await breaker.read(read_source) == schedule
    assert calls == 3