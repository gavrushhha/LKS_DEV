"""Контракт и HTTP-сценарии карточки занятия Т4.2."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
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
URL = "/api/v1/schedule/entries"
HEADERS = {"Authorization": "Bearer local-test"}
SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_text(encoding="utf-8")
)


def validate_response(response):
    """Проверить реальный ответ по независимому эталону OpenAPI."""
    operation = SPEC["paths"][URL + "/{entry_id}"]["get"]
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


async def test_entry_and_cache(client, entry_source):
    """Вернуть карточку, заполнить source и повторно прочитать её без обращения к источнику."""
    first = await client.get(URL + "/mock-001", headers=HEADERS)
    assert first.status_code == 200
    validate_response(first)
    body = first.json()
    assert body["id"] == "mock-001" and body["date"] == "2026-11-30"
    assert body["source"]["system"] == "mock"
    assert all(body["source"][name] for name in ("updated_at", "fetched_at"))
    assert first.headers["X-Data-Stale"] == "false"
    assert first.headers["Cache-Control"] == "no-store"
    repeat = await client.get(URL + "/mock-001", headers=HEADERS)
    assert repeat.json() == body
    entry_source[0].fetch_entry.assert_awaited_once_with("mock-001")


@pytest.mark.parametrize("entry_id", ["missing", "mock-004", "0001", "1' OR '1'='1"])
async def test_not_found(client, entry_source, entry_id):
    """Вернуть 404 для отсутствующего, отменённого или отличающегося исходного ID."""
    response = await client.get(URL + "/" + entry_id, headers=HEADERS)
    assert response.status_code == 404
    validate_response(response)
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["code"] == "not_found" and response.json()["trace_id"]
    entry_source[0].fetch_entry.assert_awaited_once_with(entry_id)


async def test_identifier_length(client, entry_source):
    """Отклонить слишком длинный ID до обращения к источнику."""
    response = await client.get(URL + "/" + "x" * 65, headers=HEADERS)
    assert response.status_code == 400
    validate_response(response)
    entry_source[0].fetch_entry.assert_not_awaited()


async def test_entry_cache_does_not_mix_identifiers(client, entry_source):
    """Не выдать карточку другого занятия при попадании в кэш."""
    for identifier in ("mock-001", "mock-003", "mock-001"):
        response = await client.get(URL + "/" + identifier, headers=HEADERS)
        assert response.status_code == 200 and response.json()["id"] == identifier
    assert entry_source[0].fetch_entry.await_count == 2


async def test_missing_credentials(client, entry_source):
    """Не раскрыть карточку без аутентификации."""
    response = await client.get(URL + "/mock-001")
    assert response.status_code == 401
    validate_response(response)
    entry_source[0].fetch_entry.assert_not_awaited()


@pytest.mark.parametrize("role", ["student", "teacher", "parent", "curator", "unknown"])
async def test_scoped_roles_fail_closed(client, entry_source, monkeypatch, role):
    """Запретить доступ по произвольному ID до подключения правил видимости Т4.5."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("user", "user", (role,)))
    response = await client.get(URL + "/mock-001", headers=HEADERS)
    assert response.status_code == 403
    validate_response(response)
    entry_source[0].fetch_entry.assert_not_awaited()


async def test_admin_can_read(client, entry_source, monkeypatch):
    """Разрешить администратору чтение карточки."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("admin", "admin", ("admin",))
    )
    assert (await client.get(URL + "/mock-001", headers=HEADERS)).status_code == 200


async def test_source_failure_and_saved_copy(client, entry_source):
    """Различить отсутствие занятия, недоступность источника и резервную выдачу."""
    source, fresh, _ = entry_source
    initial = await client.get(URL + "/mock-001", headers=HEADERS)
    fresh.clear()
    source.available = False
    stale = await client.get(URL + "/mock-001", headers=HEADERS)
    assert stale.status_code == 200 and stale.json() == initial.json()
    assert stale.headers["X-Data-Stale"] == "true"
    failure = await client.get(URL + "/mock-002", headers=HEADERS)
    assert failure.status_code == 503
    validate_response(failure)
    assert failure.json()["code"] == "schedule_source_unavailable"


async def test_service_not_configured(client, entry_source, monkeypatch):
    """Не выдавать 404 вместо отсутствующего подключения источника."""
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: None)
    response = await client.get(URL + "/mock-001", headers=HEADERS)
    assert response.status_code == 503
    validate_response(response)


async def test_snapshot_age_and_sync_failure(client, entry_source, monkeypatch):
    """Применить к карточке правило возраста снимка из коллекции Т4.1."""
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    source = entry_source[0]
    page = await MockScheduleSource().fetch_entry("mock-001")
    page.data_as_of = datetime.now(UTC) - timedelta(hours=25)
    source.fetch_entry.return_value = page
    source.fetch_entry.side_effect = None
    response = await client.get(URL + "/mock-001", headers=HEADERS)
    assert response.status_code == 200 and response.headers["X-Data-Stale"] == "true"


def test_openapi_entry_contract():
    """Включить карточку в общую сверку маршрутов, ответов, параметров и авторизации."""
    verify_openapi_contract(app.openapi())


async def test_entry_connection_error_is_503(client, entry_source, monkeypatch):
    """Преобразовать ConnectionError сервиса карточки в 503 Problem."""
    service = AsyncMock(spec=ScheduleService)
    service.read_entry.side_effect = ConnectionError("db down")
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    response = await client.get(URL + "/mock-001", headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    validate_response(response)


async def test_entry_cache_shared_across_students_in_same_group(client, entry_source, monkeypatch):
    """Два студента одной группы переиспользуют один ключ кэша карточки."""
    source = entry_source[0]
    page = await MockScheduleSource().fetch_entry("mock-001")
    group_id = page.items[0].group.id
    student_a = User("u-a", "alice", ("student",), schedule_group_ids=(group_id,))
    student_b = User("u-b", "bob", ("student",), schedule_group_ids=(group_id,))

    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: student_a)
    first = await client.get(URL + "/mock-001", headers=HEADERS)
    assert first.status_code == 200

    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: student_b)
    second = await client.get(URL + "/mock-001", headers=HEADERS)
    assert second.status_code == 200
    assert second.json() == first.json()
    assert source.fetch_entry.await_count == 1
