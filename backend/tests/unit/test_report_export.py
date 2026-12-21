"""Проверки синхронного экспорта отчётов."""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from pypdf import PdfReader

from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.report_deps import get_report_data_service
from app.domain.report_types import ReportType
from app.main import app
from app.repositories.report_jobs import ReportJobRepository
from app.services.journal_read_access import JournalReadAccess
from app.services.journal_summary import JournalSummaryService
from app.services.report_data import ReportDataService, SummaryReportAdapter


@pytest.mark.parametrize("format", ["xlsx", "pdf"])
@pytest.mark.parametrize("rows", [[], [{"student": "=1+1", "avg": 4.5, "brs_points": 80}]])
async def test_export_opens_and_contains_rows(format, rows, monkeypatch):
    """Открыть файл с данными и без них, проверить защиту от формул."""
    service = AsyncMock()
    service.estimate.return_value = 0
    service.build.return_value = rows
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", ("teacher",)))
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/export",
            json={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": format},
        )
    assert response.status_code == 200
    if format == "xlsx":
        sheet = load_workbook(BytesIO(response.content)).active
        if rows:
            assert sheet["A3"].value == "=1+1"
            assert sheet["A3"].data_type == "s"
    else:
        text = PdfReader(BytesIO(response.content)).pages[0].extract_text()
        assert "Студент" in text
        if rows:
            assert "=1+1" in text


async def test_denied_source_returns_403(monkeypatch):
    """Вернуть отказ источника до формирования файла."""
    service = AsyncMock()
    service.estimate.return_value = 0
    service.build.side_effect = ApiError(403, "insufficient_scope", "Нет доступа")
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", ("teacher",)))
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/export",
            json={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
        )
    assert response.status_code == 403


async def test_other_offering_is_denied_before_data_read(monkeypatch):
    """Проверить отказ на чужой offering через настоящую авторизацию сводки."""
    session = AsyncMock()
    session.execute.return_value = MagicMock(**{"all.return_value": []})
    access = AsyncMock()
    repository = AsyncMock()
    summary = JournalSummaryService(repository, JournalReadAccess(session, access), AsyncMock())
    service = ReportDataService({ReportType.GRADES: SummaryReportAdapter(summary, ReportType.GRADES)})
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "teacher", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/export",
            json={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
        )
    assert response.status_code == 403
    repository.read.assert_not_awaited()


async def test_large_report_returns_explicit_error(monkeypatch):
    """Не формировать синхронно отчёт сверх установленного лимита."""
    service = AsyncMock()
    service.estimate.return_value = 0
    service.build.return_value = [{}] * 2001
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", ("teacher",)))
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/export",
            json={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
        )
    assert response.status_code == 503
    assert response.json()["code"] == "report_async_unavailable"


async def test_large_report_creates_job_when_worker_available(monkeypatch):
    """Крупный отчёт ставится в очередь и возвращает идентификатор."""
    job = SimpleNamespace(id=uuid4(), status="queued")
    enqueue = AsyncMock(return_value=job)
    monkeypatch.setattr(ReportJobRepository, "enqueue", enqueue)
    service = AsyncMock()
    service.estimate.return_value = 10000
    service.build.return_value = [{}] * 2001
    session = AsyncMock()
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(app.state, "db_sessions", factory, raising=False)
    monkeypatch.setattr(app.state, "report_worker_available", True, raising=False)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "t", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/export",
            json={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
        )
    assert response.status_code == 202
    assert response.json()["job_id"] == str(job.id)
    enqueue.assert_awaited_once()
    service.build.assert_not_awaited()
