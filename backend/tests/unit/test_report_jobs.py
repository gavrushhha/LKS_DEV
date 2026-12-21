"""Проверки нормализации параметров фонового отчёта."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app import main
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.core.report_deps import get_report_data_service
from app.domain.report_types import ReportFormat
from app.integrations.access_stub import StubAccessProvider, StubPolicy, StubPrincipal
from app.main import app
from app.repositories.report_jobs import ReportJobRepository
from app.schemas.reports import ReportExportRequest
from app.services.report_jobs import ReportJobWorker, report_request_hash


def test_hash_depends_on_type_format_and_normalized_parameters():
    """Одинаковые параметры дают одинаковый хеш, формат влияет на результат."""
    offering = str(uuid4())
    first = ReportExportRequest.model_validate(
        {"type": "grades", "params": {"offering_id": offering}, "format": "pdf"}
    )
    equivalent = ReportExportRequest.model_validate(
        {"format": "pdf", "params": {"to": None, "offering_id": offering}, "type": "grades"}
    )
    other = first.model_copy(update={"format": ReportFormat.XLSX})
    assert report_request_hash(first) == report_request_hash(equivalent)
    assert report_request_hash(first) != report_request_hash(other)


@pytest.mark.asyncio
async def test_enqueue_returns_existing_active_job():
    """Повтор владельца возвращает существующую активную задачу."""
    session = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    session.execute = AsyncMock()
    existing = MagicMock()
    session.scalar = AsyncMock(return_value=existing)
    request = ReportExportRequest.model_validate(
        {"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "pdf"}
    )
    assert await ReportJobRepository(session).enqueue(uuid4(), request) is existing
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_old_worker_cannot_finish_reclaimed_job():
    """Устаревший обработчик не может перезаписать результат нового."""
    session = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    session.scalar = AsyncMock(return_value=None)
    with pytest.raises(ValueError):
        await ReportJobRepository(session).finish(
            uuid4(), claim_token=uuid4(), file_key="reports/test", expires_at=datetime.now(UTC)
        )


@pytest.mark.asyncio
async def test_worker_stores_report_and_marks_done():
    """Выполнить задание и сохранить закрытый файл со сроком действия."""
    owner = uuid4()
    job = SimpleNamespace(
        id=uuid4(),
        owner_id=owner,
        claim_token=uuid4(),
        request={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
    )
    queue, identity, data, files = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    queue.claim.return_value = job
    identity.resolve.return_value = User(str(owner), "user", ("teacher",))
    data.build.return_value = []
    assert await ReportJobWorker(queue, identity, data, files).run_once()
    files.put.assert_awaited_once()
    queue.finish.assert_awaited_once()
    queue.fail.assert_not_awaited()


@pytest.mark.asyncio
async def test_dev_identity_resolver_uses_only_trusted_principals():
    """Восстановить dev-личность только из серверной политики."""
    owner = uuid4()
    provider = StubAccessProvider(
        StubPolicy(principals=(StubPrincipal(id=owner, login="t", roles=("teacher",)),), token_hashes={})
    )
    user = await provider.resolve(owner)
    assert user.id == str(owner) and user.roles == ("teacher",)
    with pytest.raises(ApiError) as error:
        await provider.resolve(uuid4())
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_worker_records_denied_access_without_writing():
    """Отказ при повторной проверке доступа приводит к failed."""
    owner = uuid4()
    job = SimpleNamespace(
        id=uuid4(),
        owner_id=owner,
        claim_token=uuid4(),
        request={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
    )
    queue, identity, data, files = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    queue.claim.return_value = job
    identity.resolve.return_value = User(str(owner), "user", ("teacher",))
    data.build.side_effect = ApiError(403, "insufficient_scope", "Нет доступа")
    assert await ReportJobWorker(queue, identity, data, files).run_once()
    queue.fail.assert_awaited_once_with(job.id, claim_token=job.claim_token, error_code="insufficient_scope")
    files.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_retries_policy_read_and_logs_only_error_type(monkeypatch):
    """Повторить чтение политики после сбоя и записать только тип ошибки."""
    sessions = MagicMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=object())
    sessions.return_value.__aexit__ = AsyncMock(return_value=False)
    application = SimpleNamespace(state=SimpleNamespace(db_sessions=sessions, statement_files=object()))
    read_policy = MagicMock(side_effect=[OSError(), object()])
    run_once = AsyncMock(return_value=False)
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    warning = MagicMock()
    monkeypatch.setattr(StubAccessProvider, "from_file", read_policy)
    monkeypatch.setattr(main, "ReportJobWorker", MagicMock(return_value=SimpleNamespace(run_once=run_once)))
    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(main, "logger", SimpleNamespace(warning=warning))

    with pytest.raises(asyncio.CancelledError):
        await main._run_report_jobs(application)

    warning.assert_called_once_with("report_worker_unavailable", error_type="OSError")
    assert read_policy.call_count == 2
    run_once.assert_awaited_once()
    assert sleep.await_args_list == [call(5), call(2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("expired,expected", [(True, 410), (False, 200)])
async def test_download_checks_expiry_and_rechecks_data_access(expired, expected, monkeypatch):
    """Истёкший файл не выдаётся; доступ к действующему проверяется повторно."""
    owner, job_id = uuid4(), uuid4()
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(
        status="done",
        file_key="reports/test.xlsx",
        expires_at=datetime.now(UTC) + timedelta(seconds=-10 if expired else 300),
        request={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
    )
    service, files = AsyncMock(), AsyncMock()
    files.get.return_value = b"report"
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(owner), "t", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    monkeypatch.setattr(app.state, "statement_files", files, raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/v1/reports/jobs/{job_id}/download")
    assert response.status_code == expected
    if expired:
        service.authorize.assert_not_awaited()
        files.get.assert_not_awaited()
    else:
        service.authorize.assert_awaited_once()
        service.build.assert_not_awaited()
        files.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_download_denies_revoked_access_without_reading_file(monkeypatch):
    """После отзыва прав файл не читается и сводка не пересчитывается."""
    owner = uuid4()
    session, service, files = AsyncMock(), AsyncMock(), AsyncMock()
    session.scalar.return_value = SimpleNamespace(
        status="done",
        file_key="reports/test.xlsx",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        request={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "xlsx"},
    )
    service.authorize.side_effect = ApiError(403, "insufficient_scope", "Нет доступа")
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(owner), "t", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    monkeypatch.setattr(app.state, "statement_files", files, raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/v1/reports/jobs/{uuid4()}/download")
    assert response.status_code == 403
    service.build.assert_not_awaited()
    files.get.assert_not_awaited()
