"""Проверка свежего кэша и резервной копии расписания."""

from datetime import date
from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.http_metrics import registry
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key
from app.core.schedule_deps import get_schedule_service
from app.main import app
from app.schemas.schedule import ScheduleEntry, ScheduleList
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_fallback import ScheduleSnapshotStore
from app.services.schedule_service import ScheduleService, ScheduleSource


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("Тестовый отказ"),
        asyncpg.CannotConnectNowError("Тестовый отказ"),
        asyncpg.QueryCanceledError("Тестовый отказ"),
        ApiError(503, "schedule_source_unavailable", "Тестовый отказ"),
        ApiError(503, "schedule_snapshot_missing", "Нет снимка ЛКС"),
    ],
)
async def test_schedule_stale_response(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Проверить кэш, резервную копию и изоляцию запросов при отказе источника."""
    counts = {
        kind: registry.get_sample_value(
            "lks_schedule_http_request_duration_seconds_count", {"cache_status": kind}
        )
        or 0
        for kind in ("hit", "miss", "stale")
    }
    day = date(2027, 2, 1)
    user = User("test-user", "test-user", ("methodist",))
    schedule = ScheduleList(items=[ScheduleEntry(id="lesson-1", date=day, pair_number=2)])

    source = Mock(spec=ScheduleSource)
    source.fetch = AsyncMock(return_value=schedule)
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    cache.get.return_value = None
    service = ScheduleService(source, cache, access_scope="test:all")

    saved: dict[str, ScheduleList] = {}
    snapshots = AsyncMock(spec=ScheduleSnapshotStore)
    snapshots.save.side_effect = lambda key, value: saved.__setitem__(key, value)
    snapshots.load.side_effect = lambda key: saved.get(key)

    monkeypatch.setattr(app.state, "schedule_snapshots", snapshots, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)

    key = build_schedule_cache_key(
        user_id=user.id,
        roles=user.roles,
        access_scope=service.access_scope,
        date_from=day,
        date_to=day,
        group_id="101",
    )
    params = {
        "group_id": "101",
        "date_from": day.isoformat(),
        "date_to": day.isoformat(),
    }
    headers = {"Authorization": "Bearer test"}
    url = "/api/v1/schedule"

    # При первом запросе читаем источник и сохраняем обе копии.
    fresh = await client.get(url, params=params, headers=headers)
    assert fresh.status_code == 200
    assert fresh.headers["X-Data-Stale"] == "false"
    assert fresh.json() == schedule.model_dump(mode="json")
    snapshots.save.assert_awaited_once_with(key, schedule)
    cache.set.assert_awaited_once_with(key, schedule, 60, revision="0")

    # При попадании в свежий кэш повторно источник не читаем.
    cache.get.return_value = schedule
    cached = await client.get(url, params=params, headers=headers)
    assert cached.status_code == 200
    assert cached.headers["X-Data-Stale"] == "false"
    assert cached.json() == fresh.json()
    assert source.fetch.await_count == 1

    # Свежего кэша нет, источник отказал — возвращаем резервную копию.
    cache.get.return_value = None
    source.fetch.side_effect = failure
    stale = await client.get(url, params=params, headers=headers)
    assert stale.status_code == 200
    assert stale.headers["X-Data-Stale"] == "true"
    assert stale.json() == fresh.json()
    for kind in ("hit", "miss", "stale"):
        assert (
            registry.get_sample_value(
                "lks_schedule_http_request_duration_seconds_count", {"cache_status": kind}
            )
            == counts[kind] + 1
        )
    snapshots.load.assert_awaited_once_with(key)

    # Для другой группы нельзя возвращать чужую резервную копию.
    other_group = await client.get(url, params=params | {"group_id": "102"}, headers=headers)
    assert other_group.status_code == 503
    assert other_group.json()["code"] == "schedule_source_unavailable"
    assert snapshots.load.await_args.args[0] != key

    # Без резервной копии возвращаем 503; устаревшие данные не сохраняем как свежие.
    saved.clear()
    unavailable = await client.get(url, params=params, headers=headers)
    assert unavailable.status_code == 503
    assert unavailable.headers["content-type"].startswith("application/problem+json")
    assert unavailable.json()["code"] == "schedule_source_unavailable"
    # Отсутствие снимка одной области не блокирует чтение других областей.
    assert source.fetch.await_count == (
        4 if isinstance(failure, ApiError) and failure.code == "schedule_snapshot_missing" else 2
    )
    cache.set.assert_awaited_once_with(key, schedule, 60, revision="0")
    snapshots.save.assert_awaited_once_with(key, schedule)


def test_schedule_openapi_documents_fallback() -> None:
    """Контракт описывает признак устаревания и формат ошибки без снимка."""
    responses = app.openapi()["paths"]["/api/v1/schedule"]["get"]["responses"]
    assert set(responses["200"]["headers"]["X-Data-Stale"]["schema"]["enum"]) == {"true", "false"}
    assert set(responses["503"]["content"]) == {"application/problem+json"}


@pytest.mark.parametrize("sync_error", [None, "Сбой синхронизации Тандема"])
async def test_snapshot_cache_respects_sync_failure(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, sync_error: str | None
) -> None:
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    user = User("test-user", "test-user", ("methodist",))
    source = Mock(spec=ScheduleSource)
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    cache.get.return_value = ScheduleList()
    service = ScheduleService(source, cache)
    store = AsyncMock()
    store.load.return_value = {"last_error": sync_error}
    monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)
    monkeypatch.setattr(app.state, "schedule_snapshots", AsyncMock(), raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    response = await client.get(
        "/api/v1/schedule?group_id=101&date_from=2027-02-01&date_to=2027-02-01",
        headers={"Authorization": "Bearer test"},
    )
    assert response.status_code == 200
    assert response.headers["X-Data-Stale"] == ("true" if sync_error else "false")
    source.fetch.assert_not_called()


async def test_snapshot_older_than_24_hours_marks_schedule_stale_without_last_error(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Выставить X-Data-Stale: true при возрасте снимка > 24 часов даже без last_error в Redis."""
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    user = User("test-user", "test-user", ("methodist",))
    old_as_of = datetime.now(UTC) - timedelta(hours=25)
    source = Mock(spec=ScheduleSource)
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    cache.get.return_value = ScheduleList(data_as_of=old_as_of)
    service = ScheduleService(source, cache)
    store = AsyncMock()
    store.load.return_value = {"last_error": None}
    monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)
    monkeypatch.setattr(app.state, "schedule_snapshots", AsyncMock(), raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    response = await client.get(
        "/api/v1/schedule?group_id=101&date_from=2027-02-01&date_to=2027-02-01",
        headers={"Authorization": "Bearer test"},
    )
    assert response.status_code == 200
    assert response.headers["X-Data-Stale"] == "true"
