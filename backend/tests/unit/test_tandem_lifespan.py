"""Тесты жизненного цикла TandemClient, зависимости и проверки готовности."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import SecretStr
from starlette.requests import Request

from app.api.v1 import system
from app.core.deps import get_tandem_client
from app.main import app as main_app
from app.main import lifespan
from app.source.tandem.client import TandemClient


def _mock_infra(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Подменить инфраструктурные клиенты в lifespan и вернуть мок TandemClient."""
    db_engine = MagicMock()
    db_engine.dispose = AsyncMock()
    redis_client = MagicMock()
    redis_client.aclose = AsyncMock()
    monkeypatch.setattr("app.main.create_lks_engine", lambda *_args, **_kwargs: db_engine)
    monkeypatch.setattr("app.main.Redis.from_url", lambda *_args, **_kwargs: redis_client)

    client = MagicMock()
    client.close = AsyncMock()
    client.connect = AsyncMock()
    monkeypatch.setattr("app.main.TandemClient", lambda: client)
    return client


async def _ok_check(_request: Request) -> None:
    """Заглушка успешной проверки сторонних зависимостей."""


def _patch_ready_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменить в /ready сторонние проверки, оставив реальную check_tandem."""
    monkeypatch.setattr(
        system,
        "CHECKS",
        {
            "lks_db": _ok_check,
            "redis": _ok_check,
            "rabbitmq": _ok_check,
            "tandem_source": system.check_tandem,
        },
    )


async def test_lifespan_closes_client_on_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверить ленивую инициализацию и закрытие TandemClient при остановке."""
    client = _mock_infra(monkeypatch)
    app = FastAPI()

    async with lifespan(app):
        assert app.state.tandem_client is client
        client.connect.assert_not_awaited()
        client.close.assert_not_awaited()
        external_http = app.state.external_http
        assert not external_http.is_closed

    client.close.assert_awaited_once()
    assert external_http.is_closed


async def test_lifespan_closes_client_after_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверить закрытие TandemClient даже при исключении внутри lifespan."""
    client = _mock_infra(monkeypatch)
    with pytest.raises(RuntimeError, match="failure"):
        async with lifespan(FastAPI()):
            raise RuntimeError("failure")
    client.close.assert_awaited_once()


async def test_dependency_connects_shared_client_on_demand(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверить подключение общего TandemClient через get_tandem_client."""
    client = _mock_infra(monkeypatch)
    app = FastAPI()
    request = Request({"type": "http", "app": app})

    async with lifespan(app):
        assert await get_tandem_client(request) is client
        assert await get_tandem_client(request) is client
        assert client.connect.await_count == 2
    client.close.assert_awaited_once()


async def test_ready_replica_with_dsn_runs_select_1(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверить вызов connect и SELECT 1 в /ready при tandem_mode == replica с DSN."""
    tandem_client = MagicMock()
    tandem_client.connect = AsyncMock()
    tandem_client.fetch = AsyncMock(return_value=[{"?column?": 1}])
    monkeypatch.setattr(main_app.state, "tandem_client", tandem_client, raising=False)
    monkeypatch.setattr(system.settings, "tandem_mode", "replica")
    monkeypatch.setattr(system.settings, "app_env", "dev")
    monkeypatch.setattr(system.settings, "tandem_db_dsn", SecretStr("postgresql+asyncpg://u:p@h:5432/db"))
    _patch_ready_checks(monkeypatch)

    response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["tandem_source"] == "ok"
    tandem_client.connect.assert_awaited_once()
    tandem_client.fetch.assert_awaited_once_with("SELECT 1")


async def test_ready_snapshot_mode_skips_tandem_check(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверить пропуск проверки Тандема в /ready при tandem_mode == snapshot."""
    tandem_client = MagicMock()
    tandem_client.connect = AsyncMock()
    tandem_client.fetch = AsyncMock()
    monkeypatch.setattr(main_app.state, "tandem_client", tandem_client, raising=False)
    monkeypatch.setattr(system.settings, "tandem_mode", "snapshot")
    monkeypatch.setattr(system.settings, "app_env", "stage")
    monkeypatch.setattr(system.settings, "tandem_db_dsn", SecretStr(""))
    _patch_ready_checks(monkeypatch)

    response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["tandem_source"] == "ok"
    tandem_client.connect.assert_not_awaited()
    tandem_client.fetch.assert_not_awaited()


async def test_ready_dev_without_dsn_skips_tandem_check(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверить пропуск проверки Тандема в /ready в dev без TANDEM_DB_DSN."""
    tandem_client = MagicMock()
    tandem_client.connect = AsyncMock()
    tandem_client.fetch = AsyncMock()
    monkeypatch.setattr(main_app.state, "tandem_client", tandem_client, raising=False)
    monkeypatch.setattr(system.settings, "tandem_mode", "replica")
    monkeypatch.setattr(system.settings, "app_env", "dev")
    monkeypatch.setattr(system.settings, "tandem_db_dsn", SecretStr(""))
    _patch_ready_checks(monkeypatch)

    response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["tandem_source"] == "ok"
    tandem_client.connect.assert_not_awaited()
    tandem_client.fetch.assert_not_awaited()


async def test_ready_stage_without_dsn_marks_tandem_unavailable(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверить ответ 503 и статус unavailable для Тандема в stage без DSN."""
    monkeypatch.setattr(main_app.state, "tandem_client", TandemClient(), raising=False)
    monkeypatch.setattr(system.settings, "tandem_mode", "replica")
    monkeypatch.setattr(system.settings, "app_env", "stage")
    monkeypatch.setattr(system.settings, "tandem_db_dsn", SecretStr(""))
    _patch_ready_checks(monkeypatch)

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["tandem_source"] == "unavailable"
