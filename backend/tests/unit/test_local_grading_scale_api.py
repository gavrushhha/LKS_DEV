"""Проверки создания локального шаблона шкалы через API."""

from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.core.deps import User, get_current_user
from app.core.grading_scale_deps import get_grading_scale_service
from app.main import app
from app.schemas.dictionaries import GradingScale


@pytest.mark.parametrize("role", ["methodist", "admin"])
async def test_create_local_scale(client: AsyncClient, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """Разрешить создание локальных шаблонов подтверждённым ролям."""
    payload = {"name": "Шкала", "values": ["2", "3"], "pass_value": "3"}
    service = Mock()
    service.create_local_scale = AsyncMock(return_value=GradingScale(id=uuid4(), **payload))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", (role,)))
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.post("/api/v1/grading-scales", json=payload)
    assert response.status_code == 201
    assert response.json()["values"] == ["2", "3"]
    service.create_local_scale.assert_awaited_once()


@pytest.mark.parametrize("role", ["student", "parent", "teacher", "curator"])
async def test_create_local_scale_forbidden(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Запретить создание шаблона ролям без соответствующего права."""
    service = Mock()
    service.create_local_scale = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", (role,)))
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.post("/api/v1/grading-scales", json={"name": "Шкала", "values": ["3"]})
    assert response.status_code == 403
    service.create_local_scale.assert_not_awaited()
