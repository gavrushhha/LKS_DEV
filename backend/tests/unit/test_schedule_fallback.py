"""Тесты возврата расписания при недоступности источника."""

from datetime import date

import pytest

from app.core.errors import ApiError
from app.schemas.schedule import ScheduleEntry, ScheduleList
from app.services.schedule_fallback import read_schedule_with_fallback
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker


class MemorySnapshotStore:
    """Хранит тестовые снимки расписания в памяти."""

    def __init__(self) -> None:
        self._snapshots: dict[str, ScheduleList] = {}

    async def save(self, cache_key: str, schedule: ScheduleList) -> None:
        """Сохраняет расписание по ключу запроса."""
        self._snapshots[cache_key] = schedule

    async def load(self, cache_key: str) -> ScheduleList | None:
        """Возвращает расписание, если для ключа есть снимок."""
        return self._snapshots.get(cache_key)


async def test_source_outage_returns_snapshot_only_for_matching_key() -> None:
    """При сбое группа получает свою сохранённую выборку либо ошибку 503."""
    snapshots = MemorySnapshotStore()
    breaker = ScheduleCircuitBreaker()
    group_101_key = "schedule:v1:test-group-101"
    group_102_key = "schedule:v1:test-group-102"
    schedule = ScheduleList(
        items=[
            ScheduleEntry(id="lesson-1", date=date(2027, 2, 1), pair_number=2),
        ],
    )

    async def available_source() -> ScheduleList:
        return schedule

    async def unavailable_source() -> ScheduleList:
        raise ConnectionError("Тестовый источник недоступен")

    fresh = await read_schedule_with_fallback(group_101_key, available_source, snapshots, breaker)
    assert fresh.schedule == schedule
    assert fresh.is_stale is False

    stale = await read_schedule_with_fallback(group_101_key, unavailable_source, snapshots, breaker)
    assert stale.schedule == schedule
    assert stale.is_stale is True

    with pytest.raises(ApiError) as error:
        await read_schedule_with_fallback(group_102_key, unavailable_source, snapshots, breaker)

    assert error.value.status_code == 503
    assert error.value.code == "schedule_source_unavailable"
