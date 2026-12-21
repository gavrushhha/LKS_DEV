"""Проверки ручного запуска расписаний отчётов."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.core.report_deps import get_report_data_service
from app.main import app
from app.repositories.report_jobs import ReportJobRepository


@pytest.mark.parametrize("found", [True, False])
async def test_manual_schedule_run(found, monkeypatch):
    """Владелец запускает задание; чужое расписание не раскрывается."""
    monkeypatch.setattr(settings, "app_env", "dev")
    owner, identifier, job_id = uuid4(), uuid4(), uuid4()
    session = AsyncMock()
    session.scalar.return_value = (
        SimpleNamespace(request={"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "pdf"})
        if found
        else None
    )
    service = AsyncMock()
    enqueue = AsyncMock(return_value=SimpleNamespace(id=job_id, status="queued"))
    monkeypatch.setattr(ReportJobRepository, "enqueue", enqueue)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(app.state, "db_sessions", factory, raising=False)
    monkeypatch.setattr(app.state, "report_worker_available", True, raising=False)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(owner), "t", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/v1/reports/dev/schedules/{identifier}/run")
    assert response.status_code == (202 if found else 404)
    if found:
        assert response.json()["job_id"] == str(job_id)
        service.authorize.assert_awaited_once()
        enqueue.assert_awaited_once()
    else:
        service.authorize.assert_not_awaited()
        enqueue.assert_not_awaited()
    service.build.assert_not_awaited()


async def test_manual_schedule_is_disabled_outside_dev(monkeypatch):
    """Ручной dev-маршрут не работает вне среды разработки."""
    monkeypatch.setattr(settings, "app_env", "stage")
    session, service = AsyncMock(), AsyncMock()
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "t", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/v1/reports/dev/schedules/{uuid4()}/run")
    assert response.status_code == 404
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize("cron,expected", [("0 8 * * 1-5", 201), ("60 8 * * *", 400), ("invalid", 400)])
async def test_create_schedule_validates_cron_and_access(cron, expected, monkeypatch):
    """Создать допустимое расписание и отклонить неправильные поля cron."""
    monkeypatch.setattr(settings, "app_env", "dev")
    session, service = AsyncMock(), AsyncMock()
    session.add = MagicMock()
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "t", ("teacher",))
    )
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, get_report_data_service, lambda: service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/reports/dev/schedules",
            json={
                "cron_expression": cron,
                "request": {"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "pdf"},
            },
        )
    assert response.status_code == expected
    if expected == 201:
        service.authorize.assert_awaited_once()
        session.commit.assert_awaited_once()
    else:
        service.authorize.assert_not_awaited()
        session.commit.assert_not_awaited()
    service.build.assert_not_awaited()
