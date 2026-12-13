"""Условные запросы расписания и связь валидатора со свежим кэшем."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient

from app.api.v1.schedule import _etag_matches
from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_deps import get_schedule_service
from app.main import app
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceInfo
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_service import ScheduleService, ScheduleSource


@pytest.mark.parametrize(
    ("header", "matches"),
    [
        (None, False),
        ('W/"abc"', True),
        ('"abc"', True),
        ('"other", W/"abc"', True),
        ('"other,W/abc", "abc"', True),
        ("*", True),
        ('"other"', False),
        ('"bad", W/"abc" garbage', False),
        ('W/"abc",', True),
        (', "other", , W/"abc"', True),
        (", ,", False),
        ('"other", ,', False),
        ('*, W/"abc"', False),
    ],
)
def test_if_none_match(header: str | None, matches: bool) -> None:
    assert _etag_matches(header, 'W/"abc"') is matches


async def test_conditional_schedule_requests(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Совпадение из кэша не вызывает источник; новая версия возвращается целиком."""
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    user = User("user", "user", ("methodist",))
    source = Mock(spec=ScheduleSource)
    fetched_at = datetime(2027, 2, 1, 10, tzinfo=UTC)
    lesson = ScheduleEntry(
        id="one", date=date(2027, 2, 1), pair_number=1, source=SourceInfo(fetched_at=fetched_at)
    )
    source.fetch = AsyncMock(return_value=ScheduleList(items=[lesson]))
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    saved: dict[str, ScheduleList] = {}
    cache.get.side_effect = lambda key, revision: saved.get(key)
    cache.set.side_effect = lambda key, value, ttl, revision: saved.__setitem__(key, value)
    service = ScheduleService(source, cache)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    monkeypatch.setattr(app.state, "schedule_snapshots", AsyncMock(), raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    params = {"group_id": "101", "date_from": "2027-02-01", "date_to": "2027-02-01"}
    url = "/api/v1/schedule"

    first = await client.get(url, params=params)
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert etag.startswith('W/"')
    assert first.headers["cache-control"] == "private, no-cache"
    repeat = await client.get(url, params=params, headers={"If-None-Match": etag})
    assert repeat.status_code == 304
    assert repeat.content == b""
    assert repeat.headers["etag"] == etag
    assert repeat.headers["x-data-stale"] == "false"
    source.fetch.assert_awaited_once()

    other = await client.get(url, params=params | {"group_id": "102"}, headers={"If-None-Match": '"wrong"'})
    assert other.status_code == 200
    assert source.fetch.await_count == 2

    multiple = await client.get(
        url, params=params, headers=[("If-None-Match", '"other",'), ("If-None-Match", etag)]
    )
    assert multiple.status_code == 304
    saved.clear()  # По истечении TTL повторно проверяем источник.
    reread_lesson = lesson.model_copy(
        update={"source": SourceInfo(fetched_at=fetched_at + timedelta(minutes=1))}
    )
    source.fetch.return_value = ScheduleList(items=[reread_lesson])
    revalidated = await client.get(url, params=params, headers={"If-None-Match": etag})
    assert revalidated.status_code == 304
    assert revalidated.content == b""
    assert revalidated.headers["etag"] == etag
    assert source.fetch.await_count == 3
    reread = await client.get(url, params=params)
    assert (
        reread.json()["items"][0]["source"]["fetched_at"] != first.json()["items"][0]["source"]["fetched_at"]
    )

    saved.clear()  # Публикация снимка инвалидирует кэш.
    source.fetch.return_value = ScheduleList(items=[reread_lesson.model_copy(update={"pair_number": 2})])
    changed = await client.get(url, params=params, headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag
    assert changed.json()["items"][0]["pair_number"] == 2

    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("student", "student", ("student",))
    )
    forbidden = await client.get(url, params=params, headers={"If-None-Match": changed.headers["etag"]})
    assert forbidden.status_code == 403


async def test_fallback_can_return_not_modified(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Резервная копия остаётся доступна при условном запросе и сбое источника."""
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    user = User("user", "user", ("methodist",))
    schedule = ScheduleList(items=[ScheduleEntry(id="one", date=date(2027, 2, 1), pair_number=1)])
    source = Mock(spec=ScheduleSource)
    source.fetch = AsyncMock(return_value=schedule)
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    cache.get.return_value = None
    snapshots = AsyncMock()
    snapshots.load.return_value = schedule
    monkeypatch.setattr(app.state, "schedule_snapshots", snapshots, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(
        app.dependency_overrides, get_schedule_service, lambda: ScheduleService(source, cache)
    )
    params = {"group_id": "101", "date_from": "2027-02-01", "date_to": "2027-02-01"}
    first = await client.get("/api/v1/schedule", params=params)
    source.fetch.side_effect = ConnectionError("unavailable")
    repeated = await client.get(
        "/api/v1/schedule", params=params, headers={"If-None-Match": first.headers["etag"]}
    )
    assert repeated.status_code == 304
    assert repeated.content == b""
    assert repeated.headers["x-data-stale"] == "true"


async def test_conditional_stale_response(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """304 сообщает актуальный признак stale даже при неизменном теле."""
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    user = User("user", "user", ("methodist",))
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    cache.get.return_value = ScheduleList()
    source = Mock(spec=ScheduleSource)
    source.fetch = AsyncMock()
    status = AsyncMock()
    status.load.return_value = {"last_error": None}
    monkeypatch.setattr(app.state, "schedule_source_status", status, raising=False)
    monkeypatch.setattr(app.state, "schedule_snapshots", AsyncMock(), raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(
        app.dependency_overrides, get_schedule_service, lambda: ScheduleService(source, cache)
    )
    params = {"group_id": "101", "date_from": "2027-02-01", "date_to": "2027-02-01"}
    first = await client.get("/api/v1/schedule", params=params)
    status.load.return_value = {"last_error": "sync failed"}
    repeated = await client.get(
        "/api/v1/schedule", params=params, headers={"If-None-Match": first.headers["etag"]}
    )
    assert repeated.status_code == 304
    assert repeated.headers["x-data-stale"] == "true"
    source.fetch.assert_not_awaited()


def test_openapi_documents_conditional_requests() -> None:
    operation = app.openapi()["paths"]["/api/v1/schedule"]["get"]
    assert any(p["name"].lower() == "if-none-match" and p["in"] == "header" for p in operation["parameters"])
    assert {"ETag", "Cache-Control", "X-Data-Stale"} <= operation["responses"]["304"]["headers"].keys()
