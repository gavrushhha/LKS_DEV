"""API-приёмка отчётов с подменёнными источниками и очередью."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from pypdf import PdfReader

from app.api.v1 import reports
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.core.report_deps import get_report_data_service
from app.domain.report_types import ReportFormat, ReportType
from app.integrations.statement_files import LocalStatementFiles
from app.main import app
from app.repositories.journal_summary import SummaryInputs
from app.repositories.report_jobs import ReportJobRepository
from app.services.brs_calculation import TandemSummaryCalculation
from app.services.journal_summary import JournalSummaryService
from app.services.report_data import ReportDataService
from app.services.report_jobs import ReportJobWorker

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("report_type", ["grades", "attendance"])
@pytest.mark.parametrize("format", ["xlsx", "pdf"])
async def test_sync_api_returns_readable_report(report_type, format, monkeypatch):
    """Получить и открыть отчёт через HTTP для двух источников и форматов."""
    user = User(str(uuid4()), "teacher", ("teacher",))
    data = AsyncMock()
    data.estimate.return_value = 0
    data.build.return_value = [{"student": "Иван", "avg": 4, "brs_points": 80, "absences": 2, "lates": 1}]
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: data)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(
            "/api/v1/reports/export",
            json={
                "type": report_type,
                "format": format,
                "params": {"offering_id": str(uuid4())},
            },
        )
    assert result.status_code == 200
    assert result.headers["content-type"] == ReportFormat(format).media_type
    assert result.headers["content-disposition"] == f'attachment; filename="{report_type}.{format}"'
    if format == "xlsx":
        assert load_workbook(BytesIO(result.content)).active["A3"].value == "Иван"
    else:
        assert "Иван" in PdfReader(BytesIO(result.content)).pages[0].extract_text()


async def test_sync_timeout_keeps_http_responsive(monkeypatch):
    """Вернуть 504 и обслужить другой запрос, пока расчёт ещё занят."""
    offering_id = uuid4()
    started, release, finished = Event(), Event(), Event()

    def calculate(inputs):
        assert inputs.offering_id == offering_id
        started.set()
        release.wait(5)
        finished.set()
        return []

    calculation = TandemSummaryCalculation()
    monkeypatch.setattr(calculation, "_calculate", calculate)
    monkeypatch.setattr(reports, "_SYNC_TIMEOUT_SECONDS", 0.3)
    repository = AsyncMock()
    repository.count_students.return_value = 1
    repository.read.return_value = SummaryInputs(offering_id, None, (), (), (), (), True)
    service = get_report_data_service(JournalSummaryService(repository, AsyncMock(), calculation))
    user = User(str(uuid4()), "teacher", ("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        export = asyncio.create_task(
            client.post(
                "/api/v1/reports/export",
                json={"type": "grades", "format": "xlsx", "params": {"offering_id": str(offering_id)}},
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 1)
            assert (await asyncio.wait_for(client.get("/health"), timeout=1)).status_code == 200
            assert not finished.is_set()
            response = await asyncio.wait_for(export, timeout=1)
            assert response.status_code == 504
            assert response.json()["code"] == "report_timeout"
            assert not finished.is_set()
        finally:
            release.set()
            await asyncio.gather(export, return_exceptions=True)


async def test_sync_timeout_includes_final_access_check(monkeypatch):
    """Вернуть 504 без файла, если актуальное решение не получено вовремя."""
    data = AsyncMock()
    data.estimate.return_value = 1
    data.build.return_value = []
    render = MagicMock(return_value=b"synthetic file")
    pending = asyncio.Event()

    async def authorize(_user, _type, _params, *, fresh):
        assert fresh
        render.assert_called_once()
        await pending.wait()

    data.authorize.side_effect = authorize
    user = User(str(uuid4()), "teacher", ("teacher",))
    monkeypatch.setattr(reports, "render_report", render)
    monkeypatch.setattr(reports, "_SYNC_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: data)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await asyncio.wait_for(
            client.post(
                "/api/v1/reports/export",
                json={"type": "grades", "format": "xlsx", "params": {"offering_id": str(uuid4())}},
            ),
            timeout=2,
        )
    assert response.status_code == 504
    assert response.json()["code"] == "report_timeout"
    assert "content-disposition" not in response.headers
    data.authorize.assert_awaited_once()


async def test_async_api_worker_status_and_download(tmp_path, monkeypatch):
    """Пройти API → очередь → обработчик → статус → скачивание."""
    owner, identifier = uuid4(), uuid4()
    user = User(str(owner), "teacher", ("teacher",))
    request = {"type": "grades", "format": "xlsx", "params": {"offering_id": str(uuid4())}}
    job = SimpleNamespace(
        id=identifier,
        owner_id=owner,
        status="queued",
        claim_token=uuid4(),
        request=request,
        file_key=None,
        expires_at=None,
        error_code=None,
    )
    data, identity = AsyncMock(), AsyncMock()
    data.estimate.return_value = 2001
    data.build.return_value = [{"student": "Иван", "avg": 4, "brs_points": 80}] * 2001
    identity.resolve.return_value = user
    queue = AsyncMock()
    queue.claim.return_value = job

    async def finish(job_id, *, claim_token, file_key, expires_at):
        assert job_id == identifier and claim_token == job.claim_token
        job.status, job.file_key, job.expires_at = "done", file_key, expires_at

    queue.finish.side_effect = finish
    files = LocalStatementFiles(tmp_path)
    enqueue = AsyncMock(return_value=job)
    monkeypatch.setattr(ReportJobRepository, "enqueue", enqueue)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    session = AsyncMock()
    session.scalar.return_value = job
    monkeypatch.setattr(app.state, "db_sessions", factory, raising=False)
    monkeypatch.setattr(app.state, "report_worker_available", True, raising=False)
    monkeypatch.setattr(app.state, "statement_files", files, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: data)
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/v1/reports/export", json=request)
        assert created.status_code == 202 and created.headers["content-type"] == "application/json"
        assert created.json() == {"job_id": str(identifier), "status": "queued"}
        data.build.assert_not_awaited()
        data.authorize.assert_not_awaited()
        invalid = await client.get("/api/v1/reports/jobs/not-a-uuid/download")
        assert invalid.status_code == 400 and invalid.json()["code"] == "validation_error"
        pending = await client.get(f"/api/v1/reports/jobs/{identifier}/download")
        assert pending.status_code == 409 and pending.json()["code"] == "report_job_not_ready"
        assert await ReportJobWorker(queue, identity, data, files).run_once()
        status = await client.get(f"/api/v1/reports/jobs/{identifier}")
        assert status.status_code == 200
        assert status.json() == {
            "id": str(identifier),
            "status": "done",
            "error_code": None,
            "expires_at": job.expires_at.isoformat().replace("+00:00", "Z"),
        }
        downloaded = await client.get(f"/api/v1/reports/jobs/{identifier}/download")
        assert downloaded.status_code == 200
        assert downloaded.headers["content-type"] == ReportFormat.XLSX.media_type
        assert load_workbook(BytesIO(downloaded.content)).active["A3"].value == "Иван"
        job.expires_at = datetime.now(UTC)
        expired = await client.get(f"/api/v1/reports/jobs/{identifier}/download")
        assert expired.status_code == 410 and expired.json()["code"] == "report_expired"


async def test_workload_source_and_forbidden_offering_are_not_hidden(monkeypatch):
    """Неподключённая нагрузка и отказ в доступе не выглядят как успех."""
    user = User(str(uuid4()), "teacher", ("teacher",))
    data = AsyncMock()
    data.estimate.return_value = 0
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: data)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for report_type, status, code in [
            ("grades", 403, "insufficient_scope"),
            ("workload", 503, "report_source_unavailable"),
        ]:
            data.build.side_effect = ApiError(status, code, "Источник недоступен")
            response = await client.post(
                "/api/v1/reports/export",
                json={
                    "type": report_type,
                    "format": "pdf",
                    "params": {"offering_id": str(uuid4())},
                },
            )
            assert response.status_code == status and response.json()["code"] == code


async def test_unconfigured_workload_source_returns_503(monkeypatch):
    """Проверить реальную сборку без подключённого источника нагрузки."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "teacher", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: ReportDataService({}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/export",
            json={
                "type": ReportType.WORKLOAD.value,
                "format": "xlsx",
                "params": {"offering_id": str(uuid4())},
            },
        )
    assert response.status_code == 503
    assert response.json()["code"] == "report_source_unavailable"
