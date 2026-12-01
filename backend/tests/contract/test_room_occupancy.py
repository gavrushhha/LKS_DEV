"""Контракт и HTTP-сценарии занятости аудиторий Т4.3."""

from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_deps import get_schedule_service
from app.main import app
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_fallback import ScheduleSnapshotStore
from app.services.schedule_service import ScheduleService
from app.source.mock.schedule import MockScheduleSource
from scripts.export_openapi import verify_openapi_contract

pytestmark = pytest.mark.contract
URL = "/api/v1/schedule/rooms/68cda925-f057-419b-b62b-f8b41b5be48f/occupancy"
HEADERS = {"Authorization": "Bearer local-test"}
SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_text(encoding="utf-8")
)


def validate_response(response):
    """Проверить реальный ответ по независимому эталону OpenAPI."""
    operation = SPEC["paths"]["/api/v1/schedule/rooms/{room_id}/occupancy"]["get"]
    media = "application/json" if response.status_code == 200 else "application/problem+json"
    schema = operation["responses"][str(response.status_code)]["content"][media]["schema"]
    Draft202012Validator(
        schema | {"components": SPEC["components"]}, format_checker=FormatChecker()
    ).validate(response.json())


@pytest.fixture
def entry_source(monkeypatch):
    """Подключить источник и независимые свежий кэш и резервную копию."""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    monkeypatch.setattr(settings, "schedule_mock_enabled", True)
    source = MockScheduleSource()
    source.fetch_entry = AsyncMock(wraps=source.fetch_entry)
    cache = Mock(spec=ScheduleCache)
    cache.get_revision = AsyncMock(return_value="0")
    fresh, saved = {}, {}

    async def save_fresh(key, value, _ttl, **_kwargs):
        fresh[key] = deepcopy(value)

    async def save_backup(key, value):
        saved[key] = deepcopy(value)

    cache.get = AsyncMock(side_effect=lambda key, *_: deepcopy(fresh.get(key)))
    cache.set = AsyncMock(side_effect=save_fresh)
    snapshots = Mock(spec=ScheduleSnapshotStore)
    snapshots.load = AsyncMock(side_effect=lambda key: deepcopy(saved.get(key)))
    snapshots.save = AsyncMock(side_effect=save_backup)
    monkeypatch.setattr(app.state, "schedule_snapshots", snapshots, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setattr(app.state, "schedule_source_status", None, raising=False)
    monkeypatch.setattr(app.state, "schedule_status_repository", None, raising=False)
    service = ScheduleService(source, cache)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    return source, fresh, saved


async def test_busy_and_cache(client, entry_source):
    """Сверить аудиторию с контрольным расписанием и повторным чтением."""
    r = await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)
    assert r.status_code == 200
    validate_response(r)
    assert [x["pair_number"] for x in r.json()["busy"]] == [1]
    assert r.json()["free_pairs"] == list(range(2, 11))
    assert (await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)).json() == r.json()


@pytest.mark.parametrize("day", ["2026-12-01", "2026-12-03"])
async def test_empty_and_cancelled(client, entry_source, day):
    """Не считать отменённую пару занятой и вернуть пустой день."""
    r = await client.get(URL, params={"date": day}, headers=HEADERS)
    assert r.status_code == 200 and r.json()["busy"] == []
    assert r.json()["free_pairs"] == list(range(1, 11))
    validate_response(r)


@pytest.mark.parametrize("params", [{}, {"date": "invalid"}])
async def test_invalid_date(client, entry_source, params):
    """Проверить обязательность и формат даты."""
    r = await client.get(URL, params=params, headers=HEADERS)
    assert r.status_code == 400
    validate_response(r)


async def test_no_auth(client, entry_source):
    """Закрыть чтение без токена."""
    assert (await client.get(URL, params={"date": "2026-11-30"})).status_code == 401


async def test_stale_and_unavailable(client, entry_source):
    """Различить пустую аудиторию и недоступность источника."""
    first = await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)
    entry_source[1].clear()
    entry_source[0].available = False
    stale = await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)
    assert stale.status_code == 200 and stale.json() == first.json()
    assert stale.headers["X-Data-Stale"] == "true"
    r = await client.get(URL, params={"date": "2026-12-07"}, headers=HEADERS)
    assert r.status_code == 503
    validate_response(r)


def test_contract():
    """Сверить новый маршрут с обеими эталонными спецификациями."""
    verify_openapi_contract(app.openapi())


async def test_all_pages_before_free_pairs(client, entry_source):
    """Учесть занятую пару последней страницы после 200 занятий."""
    from app.schemas.common import PageMeta
    from app.schemas.schedule import ScheduleList

    item = (await MockScheduleSource().fetch_entry("mock-001")).items[0]
    source = entry_source[0]
    source.fetch = AsyncMock(
        side_effect=[
            ScheduleList(
                items=[item.model_copy(update={"id": str(i)}) for i in range(200)],
                meta=PageMeta(next_cursor="next"),
            ),
            ScheduleList(items=[item.model_copy(update={"pair_number": 10})]),
        ]
    )
    r = await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)
    assert r.status_code == 200 and len(r.json()["busy"]) == 201
    assert r.json()["free_pairs"] == list(range(2, 10))
    assert source.fetch.await_args.kwargs["cursor"] == "next"


@pytest.mark.parametrize("role", ["student", "teacher", "parent", "curator"])
async def test_roles(client, entry_source, monkeypatch, role):
    """Ограничить просмотр занятости аудиторий ролями методиста и администратора."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", (role,)))
    assert (await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)).status_code == 403


async def test_unknown_room_is_not_a_free_room(client, entry_source):
    """Отличить неизвестный ID от существующей аудитории без занятий."""
    source = entry_source[0]
    source.fetch = AsyncMock(wraps=source.fetch)
    response = await client.get(
        "/api/v1/schedule/rooms/9999/occupancy", params={"date": "2026-11-30"}, headers=HEADERS
    )
    assert response.status_code == 404 and response.json()["code"] == "not_found"
    validate_response(response)
    source.fetch.assert_not_awaited()


async def test_occupancy_retries_once_on_snapshot_changed(client, entry_source):
    """Повторить чтение с первой страницы при смене снимка между страницами."""
    from app.core.errors import ApiError
    from app.schemas.common import PageMeta
    from app.schemas.schedule import ScheduleList

    item = (await MockScheduleSource().fetch_entry("mock-001")).items[0]
    source = entry_source[0]
    source.fetch = AsyncMock(
        side_effect=[
            ScheduleList(items=[item], meta=PageMeta(next_cursor="p2")),
            ApiError(409, "schedule_snapshot_changed", "Снимок обновился"),
            ScheduleList(items=[item.model_copy(update={"pair_number": 3})]),
        ]
    )
    response = await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)
    assert response.status_code == 200
    assert [x["pair_number"] for x in response.json()["busy"]] == [3]
    assert source.fetch.await_count == 3
    assert source.fetch.await_args_list[2].kwargs["cursor"] is None


async def test_occupancy_connection_error_is_503(client, entry_source, monkeypatch):
    """Преобразовать ConnectionError сервиса занятости в 503 Problem."""
    service = AsyncMock(spec=ScheduleService)
    service.read_occupancy.side_effect = ConnectionError("redis/db down")
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    response = await client.get(URL, params={"date": "2026-11-30"}, headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    validate_response(response)
