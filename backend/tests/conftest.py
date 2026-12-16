"""Общие фикстуры тестов."""

from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from reportlab.pdfgen import canvas
from starlette.datastructures import State

from app.core.access_deps import get_access_client
from app.integrations.access import AccessClient
from app.main import app


@pytest.fixture
def synthetic_pdf() -> bytes:
    """Создать минимальный корректный PDF без персональных данных."""
    stream = BytesIO()
    document = canvas.Canvas(stream)
    document.drawString(40, 750, "Synthetic document")
    document.save()
    return stream.getvalue()


@pytest.fixture(autouse=True)
def isolate_app_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не переносить пулы, привязанные к циклу событий, между тестами."""
    monkeypatch.setattr(app, "state", State())


@pytest.fixture
async def client() -> AsyncClient:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac  # type: ignore[misc]


@pytest.fixture
def trusted_resource_access(monkeypatch):
    """Подменить внешнее решение в прежних тестах локальных правил и формата API."""
    access = AccessClient(AsyncMock(has_access=AsyncMock(return_value=True)))
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    return access


@pytest.fixture
def isolated_gradebook_updates(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Изолировать обработчик зачётки в модульных тестах писателей журнала."""
    updates = AsyncMock()
    monkeypatch.setattr("app.repositories.journal_repository.mark_gradebook_updated", updates)
    return updates
