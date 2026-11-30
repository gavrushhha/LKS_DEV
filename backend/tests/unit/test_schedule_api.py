"""Проверки подключения кэша расписания к API и границ тестового режима."""

from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from redis.asyncio import Redis
from starlette.requests import Request

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_cache import SCHEDULE_CACHE_REVISION_KEY, ScheduleCache
from app.core.schedule_deps import get_schedule_service
from app.main import app, lifespan
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_fallback import ScheduleSnapshotStore
from app.services.schedule_service import ScheduleService
from app.source.mock.schedule import GROUP_101_ID, MockScheduleSource

PARAMS = {"date_from": "2026-11-30", "date_to": "2026-12-07", "group_id": GROUP_101_ID}
HEADERS = {"Authorization": "Bearer local-test"}


@pytest.fixture
def schedule_service(monkeypatch: pytest.MonkeyPatch):
    """Подставить сервис с настоящим тестовым источником без внешнего Redis."""
    redis = Mock(spec=Redis)
    redis.get = AsyncMock(return_value=None)
    redis.get.side_effect = lambda key: b"0" if key == SCHEDULE_CACHE_REVISION_KEY else redis.get.return_value
    redis.eval = AsyncMock(return_value=1)
    source = Mock(spec=MockScheduleSource)
    source.fetch = AsyncMock(wraps=MockScheduleSource().fetch)
    service = ScheduleService(source, ScheduleCache(redis))
    snapshots = AsyncMock(spec=ScheduleSnapshotStore)
    snapshots.load.return_value = None
    monkeypatch.setattr(app.state, "schedule_snapshots", snapshots, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    monkeypatch.setattr(settings, "app_env", "dev")
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_schedule_service] = lambda: service
    try:
        yield service, redis, source
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


async def test_api_reads_cache_on_repeat(client: AsyncClient, schedule_service) -> None:
    """Вернуть тот же JSON из кэша при повторном запросе."""
    _, redis, source = schedule_service
    first = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
    assert first.status_code == 200
    assert first.json()["items"][0]["group"]["name"] == "ИОП-ИТ-24/1"
    redis.get.return_value = redis.eval.await_args.args[5]
    second = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
    assert second.status_code == 200
    assert second.json() == first.json()
    assert source.fetch.await_count == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"date_from": "2026-12-08"},
        {"date_to": "2027-03-02"},
        {"date_from": "invalid"},
        {"limit": "201"},
        {"group_id": ""},
        {"cursor": "invalid"},
    ],
)
async def test_invalid_request_returns_problem(client: AsyncClient, schedule_service, changes) -> None:
    """Не превращать ошибки параметров или курсора в 500."""
    response = await client.get("/api/v1/schedule", params=PARAMS | changes, headers=HEADERS)
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["trace_id"]


async def test_missing_auth_does_not_read_cache(client: AsyncClient, schedule_service) -> None:
    """Проверить пользователя до чтения даже заполненного кэша."""
    _, redis, source = schedule_service
    response = await client.get("/api/v1/schedule", params=PARAMS)
    assert response.status_code == 401
    redis.get.assert_not_awaited()
    source.fetch.assert_not_awaited()


def test_swagger_uses_bearer_security_instead_of_reserved_header() -> None:
    """Объявить Bearer так, чтобы Swagger действительно отправлял заголовок."""
    schema = app.openapi()
    operation = schema["paths"]["/api/v1/schedule"]["get"]
    assert {"bearerAuth": []} in operation["security"]
    assert schema["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    assert not any(parameter["name"].lower() == "authorization" for parameter in operation["parameters"])


@pytest.mark.parametrize("authorization", ["local-test", "Basic dGVzdA==", "Bearer "])
async def test_invalid_bearer_does_not_read_cache(
    client: AsyncClient, schedule_service, authorization
) -> None:
    """Отклонить отсутствующую схему Bearer или пустой токен до чтения кэша."""
    _, redis, source = schedule_service
    response = await client.get("/api/v1/schedule", params=PARAMS, headers={"Authorization": authorization})
    assert response.status_code == 401
    redis.get.assert_not_awaited()
    source.fetch.assert_not_awaited()


async def test_unmapped_student_does_not_read_cache(client: AsyncClient, schedule_service) -> None:
    """Не разрешать все группы студенту без настроенных правил видимости."""
    _, redis, _ = schedule_service
    app.dependency_overrides[get_current_user] = lambda: User("student", "student", ("student",))
    response = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
    assert response.status_code == 403
    redis.get.assert_not_awaited()


async def test_source_outage_returns_problem_503(client: AsyncClient, schedule_service) -> None:
    """Сообщить об отказе источника без записи ошибочного ответа в Redis."""
    _, redis, source = schedule_service
    source.fetch.side_effect = ConnectionError("Тестовый отказ")
    response = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    assert response.headers["content-type"].startswith("application/problem+json")
    redis.eval.assert_not_awaited()


@pytest.mark.parametrize("environment", ["stage", "prod"])
async def test_mock_dependency_is_disabled_outside_dev(monkeypatch, environment) -> None:
    """Не выдать сервис заглушки в рабочем окружении даже при включённом флаге."""
    monkeypatch.setattr(settings, "app_env", environment)
    monkeypatch.setattr(settings, "schedule_mock_enabled", True)
    request = Request({"type": "http", "app": app})
    assert await get_schedule_service(request) is None


async def test_lifespan_initializes_and_closes_schedule_pool(monkeypatch) -> None:
    """Проверить общий клиент, ограничение ожидания и закрытие пула заглушки."""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "schedule_mock_enabled", True)
    monkeypatch.setattr(settings, "redis_dsn", SecretStr("redis://127.0.0.1:6379/15"))
    redis = Mock(spec=Redis)
    redis.aclose = AsyncMock()
    factory = Mock(return_value=redis)
    monkeypatch.setattr(Redis, "from_url", factory)
    async with lifespan(app):
        request = Request({"type": "http", "app": app})
        service = await get_schedule_service(request)
        assert service is app.state.schedule_service
        assert service is not None
        assert factory.call_count == 1
        options = factory.call_args.kwargs
        assert options["socket_timeout"] == 0.5
        assert options["socket_connect_timeout"] == 0.5
    redis.aclose.assert_awaited_once()


async def test_disabled_mock_initializes_lks_service(monkeypatch) -> None:
    """Подключить Т2 при выключенных заглушках без немедленного соединения с БД."""
    monkeypatch.setattr(settings, "schedule_mock_enabled", False)
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    async with lifespan(app):
        assert app.state.schedule_service is not None
        assert app.state.schedule_service.access_scope == "lks:snapshot:all:v1"


async def test_filters_reach_source(client: AsyncClient, schedule_service) -> None:
    """Передать период, отмены, вид занятия и страницу из API в источник."""
    _, _, source = schedule_service
    params = PARAMS | {"include_cancelled": "true", "lesson_type": "lab", "limit": "1"}
    response = await client.get("/api/v1/schedule", params=params, headers=HEADERS)
    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()["items"]] == ["mock-004"]
    args = source.fetch.await_args.kwargs
    assert args["date_from"] == date(2026, 11, 30)
    assert args["include_cancelled"] is True
    assert args["lesson_type"] == "lab"
    assert args["limit"] == 1


async def test_period_too_long_and_missing_filter_return_spec_error_codes(
    client: AsyncClient, schedule_service
) -> None:
    """Вернуть period_too_long при периоде > 92 дней и missing_filter без фильтров."""
    too_long = await client.get(
        "/api/v1/schedule",
        params=PARAMS | {"date_to": "2027-03-02"},
        headers=HEADERS,
    )
    assert too_long.status_code == 400
    assert too_long.json()["code"] == "period_too_long"

    no_filter = await client.get(
        "/api/v1/schedule",
        params={"date_from": "2026-11-30", "date_to": "2026-12-07"},
        headers=HEADERS,
    )
    assert no_filter.status_code == 400
    assert no_filter.json()["code"] == "missing_filter"
