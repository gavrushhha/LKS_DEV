"""Проверка ответов расписания при потере связи с источником."""

from datetime import date
from unittest.mock import AsyncMock

import asyncpg
import pytest
from httpx import AsyncClient

from app.api.v1.schedule import get_schedule_snapshot_key
from app.main import app
from app.schemas.schedule import ScheduleEntry, ScheduleList
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_service import ScheduleService


@pytest.mark.parametrize(
    "failure", [ConnectionError, asyncpg.CannotConnectNowError, asyncpg.QueryCanceledError]
)
async def test_schedule_stale_response(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    """API помечает ответ из снимка и возвращает 503, если снимок использовать нельзя."""
    schedule = ScheduleList(items=[ScheduleEntry(id="lesson-1", date=date(2027, 2, 1), pair_number=2)])
    source = AsyncMock(side_effect=[schedule, failure()])
    snapshots = AsyncMock()
    snapshots.load.return_value = schedule
    key = "schedule:v1:test-group-101"
    monkeypatch.setattr(ScheduleService, "_read_source", source)
    monkeypatch.setattr(app.state, "schedule_snapshots", snapshots, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_snapshot_key, lambda: key)
    url = "/api/v1/schedule?group_id=101&date_from=2027-02-01&date_to=2027-02-01"
    headers = {"Authorization": "Bearer test"}

    fresh = await client.get(url, headers=headers)
    assert fresh.status_code == 200
    assert fresh.headers["X-Data-Stale"] == "false"
    assert fresh.json() == schedule.model_dump(mode="json")
    snapshots.save.assert_awaited_once_with(key, schedule)

    stale = await client.get(url, headers=headers)
    assert stale.status_code == 200
    assert stale.headers["X-Data-Stale"] == "true"
    assert stale.json() == fresh.json()
    snapshots.load.assert_awaited_once_with(key)

    monkeypatch.delitem(app.dependency_overrides, get_schedule_snapshot_key)
    unavailable = await client.get(url, headers=headers)
    assert unavailable.status_code == 503
    assert unavailable.json()["code"] == "schedule_source_unavailable"
    assert source.await_count == 2
    snapshots.load.assert_awaited_once_with(key)


def test_schedule_openapi_documents_fallback() -> None:
    """Контракт описывает признак устаревания и формат ошибки при отсутствии снимка."""
    responses = app.openapi()["paths"]["/api/v1/schedule"]["get"]["responses"]
    assert set(responses["200"]["headers"]["X-Data-Stale"]["schema"]["enum"]) == {"true", "false"}
    assert set(responses["503"]["content"]) == {"application/problem+json"}
