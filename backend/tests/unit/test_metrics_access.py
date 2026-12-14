"""Проверка служебного доступа к метрикам."""

from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.main import create_application


async def test_metrics_requires_confirmed_service_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешить мониторинг только подтверждённой служебной роли."""
    monkeypatch.setattr(settings, "app_env", "stage")
    app = create_application()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/metrics")).status_code == 401
        headers = {"Authorization": "Bearer synthetic"}
        assert (await client.get("/metrics", headers=headers)).status_code == 503
        identity = AsyncMock()
        identity.authenticate.return_value = User("1", "synthetic", ("admin",))
        app.state.identity_provider = identity
        assert (await client.get("/metrics", headers=headers)).status_code == 403
        identity.authenticate.return_value = User("2", "synthetic-monitor", ("monitoring",))
        response = await client.get("/metrics", headers=headers)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "lks_http_requests" in response.text


async def test_dev_fallback_does_not_authorize_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не превращать локальную заглушку преподавателя в сервис мониторинга."""
    monkeypatch.setattr(settings, "app_env", "dev")
    app = create_application()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/metrics", headers={"Authorization": "Bearer synthetic"})
    assert response.status_code == 403


async def test_monitoring_role_without_provider_is_not_sufficient(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не разрешить метрики только по роли, полученной от локальной заглушки."""
    monkeypatch.setattr(settings, "app_env", "dev")
    app = create_application()
    app.dependency_overrides[get_current_user] = lambda: User("1", "synthetic", ("monitoring",))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/metrics", headers={"Authorization": "Bearer synthetic"})
    assert response.status_code == 503
