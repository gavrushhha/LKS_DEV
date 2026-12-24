"""Контракт сеток звонков, кэш и ошибки HTTP."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from jsonschema import Draft202012Validator
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_deps import get_bell_schedule_service
from app.main import app
from app.services.bell_schedule_service import BellScheduleService
from app.source.mock.schedule import MockScheduleSource
from scripts.export_openapi import verify_openapi_contract

pytestmark = pytest.mark.contract
URL = "/api/v1/schedule/bell-schedules"
AUTH = {"Authorization": "Bearer bell-test"}
SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_text(encoding="utf8")
)


@pytest.fixture
def bells(monkeypatch):
    """Подключить тестовый каталог и изолированный кэш."""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    monkeypatch.setattr(settings, "schedule_mock_enabled", True)
    source = MockScheduleSource()
    source.fetch_bells = AsyncMock(wraps=source.fetch_bells)
    stored = {}
    redis = Mock(spec=Redis)
    redis.mget = AsyncMock(side_effect=lambda *keys: [stored.get(key) for key in keys])

    async def write(_lua, count, revision_key, key, backup_key, revision, value, ttl, backup_ttl, mode):
        assert count == 3 and 0 < int(ttl) <= 60 and int(backup_ttl) <= 48 * 3600
        if mode == "restore" or stored.get(revision_key) == revision:
            stored[revision_key] = revision
            stored[key] = value
            if int(backup_ttl) > 0:
                stored[backup_key] = value
            return 1
        return 0

    redis.eval = AsyncMock(side_effect=write)
    service = BellScheduleService(source, redis, scope="dev:mock")
    monkeypatch.setitem(app.dependency_overrides, get_bell_schedule_service, lambda: service)
    return source, redis, stored, service.cache


async def test_catalog_and_cache(client, bells):
    """Получить несколько сеток и отфильтровать общий кэш по ID."""
    first = await client.get(URL, headers=AUTH)
    assert first.status_code == 200
    expected = [(1, "09:00", "10:30"), (2, "10:40", "12:10"), (3, "13:00", "14:30")]
    assert [(p["number"], p["starts_at"], p["ends_at"]) for p in first.json()[0]["pairs"]] == expected
    schema = SPEC["paths"][URL]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    Draft202012Validator(schema | {"components": SPEC["components"]}).validate(first.json())
    assert first.headers["Cache-Control"] == "no-store"
    assert (await client.get(URL, headers=AUTH)).json() == first.json()
    bells[0].fetch_bells.assert_awaited_once()
    assert first.headers["X-Data-Stale"] == "false"
    assert [item["id"] for item in first.json()] == ["7", "12"]
    assert (await client.get(URL + "?bell_schedule_id=12", headers=AUTH)).json() == [first.json()[1]]
    assert (await client.get(URL + "?bell_schedule_id=0007", headers=AUTH)).json() == [first.json()[0]]
    assert (await client.get(URL + "?bell_schedule_id=9223372036854775807", headers=AUTH)).json() == []
    bells[0].fetch_bells.assert_awaited_once()


@pytest.mark.parametrize("value", ["", "0", "-1", "x", "１", "7&bell_schedule_id=7", "9223372036854775808"])
async def test_invalid_filter(client, bells, value):
    """Отклонить неверный или повторный параметр до чтения кэша."""
    result = await client.get(f"{URL}?bell_schedule_id={value}", headers=AUTH)
    assert result.status_code == 400 and result.json()["code"] == "validation_error"
    assert result.headers["content-type"] == "application/problem+json"
    bells[1].mget.assert_not_awaited()


async def test_redis_failure(client, bells):
    """Прочитать источник при недоступном Redis."""
    bells[1].mget.side_effect = RedisConnectionError("test")
    assert (await client.get(URL, headers=AUTH)).status_code == 200
    bells[0].fetch_bells.assert_awaited_once()


async def test_corrupted_cache(client, bells):
    """Не отдавать повреждённое время из кэша."""
    await client.get(URL, headers=AUTH)
    bells[2][bells[3].key] = json.dumps({"revision": "0", "schedules": [{"id": "x"}]})
    assert (await client.get(URL, headers=AUTH)).status_code == 200
    assert bells[0].fetch_bells.await_count == 2


async def test_empty_published_data(client, bells):
    """Отдать пустой список при подтверждённой пустой публикации."""
    data = await MockScheduleSource().fetch_bells()
    data.schedules = []
    bells[0].fetch_bells = AsyncMock(return_value=data)
    response = await client.get(URL, headers=AUTH)
    assert response.status_code == 200 and response.json() == []


async def test_unavailable(client, bells):
    """Не маскировать недоступность источника пустым списком."""
    old = bells[3].key.replace("v2:", "v1:")
    bells[2][old] = bells[2]["snapshot:" + old] = json.dumps({"schedules": [{"id": "lks-observed"}]})
    bells[0].available = False
    response = await client.get(URL, headers=AUTH)
    assert response.status_code == 503 and response.json()["code"] == "schedule_source_unavailable"


async def test_no_auth(client, bells):
    """Не раскрывать данные без токена."""
    assert (await client.get(URL)).status_code == 401
    bells[1].mget.assert_not_awaited()
    bells[0].fetch_bells.assert_not_awaited()


@pytest.mark.parametrize("role", ["student", "teacher", "parent", "curator", "methodist", "admin"])
async def test_scope(client, bells, monkeypatch, role):
    """Разрешить чтение звонкового расписания всем ролям расписания."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", (role,)))
    assert (await client.get(URL, headers=AUTH)).status_code == 200


async def test_unknown_role_denied(client, bells, monkeypatch):
    """Отклонить неизвестную роль до чтения источника."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", ("unknown",)))
    assert (await client.get(URL, headers=AUTH)).status_code == 403
    bells[1].mget.assert_not_awaited()
    bells[0].fetch_bells.assert_not_awaited()


async def test_stale_publication(client, bells, monkeypatch):
    """Не терять возраст снимка при кэшировании времени пар."""
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    data = await MockScheduleSource().fetch_bells()
    data.data_as_of = datetime.now(UTC) - timedelta(hours=25)
    bells[0].fetch_bells = AsyncMock(return_value=data)
    first = await client.get(URL, headers=AUTH)
    repeat = await client.get(URL, headers=AUTH)
    assert first.headers["X-Data-Stale"] == repeat.headers["X-Data-Stale"] == "true"


def test_contract():
    """Сверить маршрут и авторизацию с двумя эталонными спецификациями."""
    verify_openapi_contract(app.openapi())


async def test_bell_backup_on_source_failure(client, bells):
    """Вернуть резерв с явным stale при отказе БД после истечения свежего кэша."""
    first = await client.get(URL, headers=AUTH)
    del bells[2][bells[3].key]
    bells[0].available = False
    response = await client.get(URL + "?bell_schedule_id=12", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == [first.json()[1]]
    assert response.headers["X-Data-Stale"] == "true"
    assert (await client.get(URL + "?bell_schedule_id=2", headers=AUTH)).json() == []
    backup = json.loads(bells[2][bells[3].backup])
    backup["data_as_of"] = (datetime.now(UTC) - timedelta(hours=49)).isoformat()
    bells[2][bells[3].backup] = json.dumps(backup)
    assert (await client.get(URL, headers=AUTH)).status_code == 503


async def test_main_copy_survives_missing_backup(client, bells):
    """Повторно проверить основную копию при отказе БД без резерва."""
    first = await client.get(URL, headers=AUTH)
    del bells[2][bells[3].backup]
    bells[0].available = False
    response = await client.get(URL + "?bell_schedule_id=12", headers=AUTH)
    assert response.status_code == 200 and response.headers["X-Data-Stale"] == "true"
    assert response.json() == [first.json()[1]]
    bells[2][bells[3].revision] = "newer"
    assert (await client.get(URL, headers=AUTH)).status_code == 503


async def test_bell_circuit_breaker_short_circuits_to_backup(client, bells):
    """При открытом circuit breaker сразу отдавать резерв без нового ожидания источника."""
    first = await client.get(URL, headers=AUTH)
    del bells[2][bells[3].key]
    bells[0].available = False
    # Первый сбой открывает circuit breaker и отдаёт резерв.
    second = await client.get(URL, headers=AUTH)
    assert second.status_code == 200 and second.json() == first.json()
    assert second.headers["X-Data-Stale"] == "true"
    calls_after_open = bells[0].fetch_bells.await_count
    # Повторный запрос при открытом breaker не дёргает источник.
    third = await client.get(URL, headers=AUTH)
    assert third.status_code == 200 and third.json() == first.json()
    assert third.headers["X-Data-Stale"] == "true"
    assert bells[0].fetch_bells.await_count == calls_after_open


def test_contract_requires_bell_get():
    """Отклонить схему с пропавшим маршрутом времени пар."""
    schema = deepcopy(app.openapi())
    del schema["paths"][URL]
    with pytest.raises(ValueError, match="bell-schedules"):
        verify_openapi_contract(schema)
