"""Общие фикстуры тестов."""

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import State

from app.main import app


@pytest.fixture(autouse=True)
def isolate_app_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не переносить пулы, привязанные к циклу событий, между тестами."""
    monkeypatch.setattr(app, "state", State())


@pytest.fixture
async def client() -> AsyncClient:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac  # type: ignore[misc]
