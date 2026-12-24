"""Проверка границ выдачи учебной нагрузки без подключения к БД."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.integrations.access import AccessClient
from app.main import app

_PATHS = ["/api/v1/workload", "/api/v1/workload/export", "/api/v1/workload/detail"]


@pytest.mark.parametrize("path", _PATHS)
async def test_workload_policy_and_authentication(path, client, monkeypatch):
    """Отклонить роли без зоны и неподтверждённый UUID до обращения к Access."""
    params = {"teacher_id": str(uuid4()), "period_id": str(uuid4()), "offering_id": str(uuid4())}
    response = await client.get(path, params=params)
    assert response.status_code == 401
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: AccessClient(provider))
    db = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
    for role in ("methodist", "admin", "student", "curator", "parent", "deanery", "department_staff"):
        user = User(params["teacher_id"], "synthetic", (role,))
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda actor=user: actor)
        response = await client.get(path, params=params)
        assert response.status_code == 403 and response.json()["code"] == "insufficient_scope"
        assert "content-disposition" not in response.headers
    for subject in ("dev", "00000000-0000-0000-0000-000000000000"):
        user = User(subject, "synthetic", ("teacher",))
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda actor=user: actor)
        response = await client.get(path, params=params)
        assert response.status_code == 503 and response.json()["code"] == "authentication_unavailable"
    db.execute.assert_not_called()
    provider.has_access.assert_not_called()


@pytest.mark.parametrize("path", _PATHS)
async def test_workload_explicit_denial_and_read_only(path, client, monkeypatch, trusted_resource_access):
    """Отклонить чужой запрос до SQL и исключить клиентскую запись плана."""
    user = User(str(uuid4()), "synthetic", ("teacher",))
    db = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
    params = {"teacher_id": str(uuid4()), "period_id": str(uuid4()), "offering_id": str(uuid4())}
    response = await client.get(path, params=params)
    assert response.status_code == 403 and response.json()["code"] == "insufficient_scope"
    assert "content-disposition" not in response.headers
    for invalid in (
        {"planned_hours": "10"},
        {"hours_plan": "10"},
        {"rate": "1"},
        {"from": "2026-01-01"},
        {"to": "2026-01-01"},
        {"from": "2026-02-01", "to": "2026-01-01"},
        {"format": "pdf"},
        {"teacher_id": "bad"},
        {"period_id": ""},
        {"offering_id": "bad"},
    ):
        assert (await client.get(path, params=params | invalid)).status_code == 400
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = await client.request(method, path, params=params, json={"planned_hours": 700})
        assert response.status_code == 405
    db.execute.assert_not_called()
    assert set(app.openapi()["paths"][path]) == {"get"}
