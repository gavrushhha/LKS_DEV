"""Доверенная личность для диагностики и документации по средам."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.main import create_application

DOC_URLS = ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect")
STATUS = "/api/v1/schedule/source-status"
HEADERS = {"Authorization": "Bearer verified"}


@pytest.fixture
async def operational(monkeypatch):
    """Собрать настоящее stage-приложение и подменить только внешний identity-транспорт."""
    monkeypatch.setattr(settings, "app_env", "stage")
    application = create_application()
    context = SimpleNamespace(roles=("operator",), error=None)

    async def authenticate(token):
        if context.error is not None:
            raise context.error
        if token != "verified":  # noqa: S105
            raise ApiError(401, "unauthorized", "Токен недействителен")
        return User("1", "verified", context.roles)

    application.state.identity_provider = AsyncMock(authenticate=AsyncMock(side_effect=authenticate))
    store = AsyncMock()
    store.load.return_value = {"last_error": "Закрытая диагностика", "is_stale": "true"}
    application.state.schedule_source_status = store
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        yield SimpleNamespace(app=application, client=client, context=context, store=store)


@pytest.mark.parametrize("roles", [("admin",), ("operator",), ("teacher", "operator")])
async def test_source_status_trusted_roles_and_no_error_details(operational, roles):
    """Разрешить только подтверждённое полномочие и исключить last_error даже для оператора."""
    operational.context.roles = roles
    response = await operational.client.get(STATUS, headers=HEADERS)
    assert response.status_code == 200
    assert "last_error" not in response.json()
    assert "Закрытая диагностика" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "role", ["student", "parent", "teacher", "methodist", "curator", "developer", "tester"]
)
async def test_source_status_denies_other_trusted_roles_before_read(operational, role):
    """Не переносить предметные или документационные роли на диагностику."""
    operational.context.roles = (role,)
    response = await operational.client.get(STATUS, headers=HEADERS)
    assert response.status_code == 403 and response.json()["code"] == "insufficient_scope"
    operational.store.load.assert_not_awaited()


@pytest.mark.parametrize("url", (STATUS, *DOC_URLS))
@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Basic verified"}, {"Authorization": "Bearer invalid"}]
)
async def test_operational_routes_require_identity(operational, url, headers):
    """Отклонить отсутствие Bearer, другую схему и невалидный токен на каждом URL."""
    response = await operational.client.get(url, headers=headers)
    assert response.status_code == 401


@pytest.mark.parametrize("url", (STATUS, *DOC_URLS))
async def test_operational_routes_default_unavailable(operational, url):
    """Закрыть доступ при ненастроенном общем production-провайдере."""
    del operational.app.state.identity_provider
    response = await operational.client.get(url, headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "authentication_unavailable"


@pytest.mark.parametrize("url", (STATUS, *DOC_URLS))
async def test_identity_transport_failure_is_not_permission(operational, url):
    """Не превращать сбой доверенной проверки в доступ."""
    operational.context.error = ConnectionError("unavailable")
    response = await operational.client.get(url, headers=HEADERS)
    assert response.status_code == 503


@pytest.mark.parametrize("url", (STATUS, *DOC_URLS))
async def test_invalid_identity_configuration_is_closed(operational, url):
    """Не считать неверно подключённый объект провайдером личности."""
    operational.app.state.identity_provider = object()
    response = await operational.client.get(url, headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "authentication_unavailable"


@pytest.mark.parametrize("url", DOC_URLS)
@pytest.mark.parametrize("role", ["developer", "tester"])
async def test_stage_documentation_allowed_roles(operational, url, role):
    """Проверить все защищённые страницы, схему и служебный redirect."""
    operational.context.roles = (role,)
    response = await operational.client.get(url, headers=HEADERS)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    if url == "/docs":
        assert "spec: {" in response.text and "url: '/openapi.json'" not in response.text
    if url == "/redoc":
        assert "Redoc.init({" in response.text and "spec-url=" not in response.text
    if url in {"/docs", "/redoc"}:
        assert HEADERS["Authorization"] not in response.text


@pytest.mark.parametrize("url", (*DOC_URLS, "/docs/", "/d%6fcs", "/redoc?url=/openapi.json"))
async def test_stage_documentation_has_no_admin_or_alias_bypass(operational, url):
    """Не разрешить документацию администратору по аналогии или обходом URL."""
    operational.context.roles = ("admin", "operator")
    response = await operational.client.get(url, headers=HEADERS, follow_redirects=True)
    assert response.status_code == 403


@pytest.mark.parametrize("environment,expected", [("dev", 200), ("prod", 404)])
@pytest.mark.parametrize("url", DOC_URLS)
async def test_documentation_dev_prod_modes(monkeypatch, environment, expected, url):
    """Сохранить обычную локальную документацию и полностью убрать её в prod."""
    monkeypatch.setattr(settings, "app_env", environment)
    application = create_application()
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        response = await client.get(url)
        assert response.status_code == expected
        assert (await client.get("/health")).status_code == 200


def test_source_status_schema_never_exposes_last_error():
    """Исключить диагностический текст из публичной схемы ответа."""
    assert (
        "last_error"
        not in create_application().openapi()["components"]["schemas"]["SourceStatus"]["properties"]
    )


@pytest.mark.parametrize("url", ["/docs", "/redoc"])
async def test_embedded_schema_cannot_close_script_element(operational, url):
    """Экранировать HTML-разделители схемы без выдачи авторизационного токена."""
    operational.context.roles = ("developer",)
    payload = "</script><img src=x onerror=alert(1)>"
    operational.app.description = payload
    response = await operational.client.get(url, headers=HEADERS)
    assert response.status_code == 200
    assert payload not in response.text
    assert r"\u003c/script\u003e" in response.text
    assert HEADERS["Authorization"] not in response.text
