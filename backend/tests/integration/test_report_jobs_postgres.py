"""Проверка очереди отчётов на выделенной тестовой PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.report_job import ReportJob
from app.repositories.report_jobs import ReportJobRepository
from app.schemas.reports import ReportExportRequest

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def report_dsn():
    """Разрешить миграции только на явно указанной базе с суффиксом _test."""
    dsn = os.getenv("LKS_REPORTS_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна выделенная PostgreSQL в LKS_REPORTS_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        raise ValueError("Требуется PostgreSQL с именем базы, оканчивающимся на _test")
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[2],
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    return dsn


async def test_concurrent_idempotency(report_dsn):
    """Повторные параллельные запросы создают одну запись."""
    engine = create_async_engine(report_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner = uuid4()
    request = ReportExportRequest.model_validate(
        {
            "type": "grades",
            "params": {"offering_id": str(uuid4())},
            "format": "pdf",
        }
    )

    async def enqueue():
        async with sessions() as session:
            return (await ReportJobRepository(session).enqueue(owner, request)).id

    try:
        first, second = await asyncio.gather(enqueue(), enqueue())
        assert first == second
        async with sessions() as session:
            jobs = list((await session.scalars(select(ReportJob).where(ReportJob.owner_id == owner))).all())
            assert len(jobs) == 1 and jobs[0].status == "queued"
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(ReportJob).where(ReportJob.owner_id == owner))
        await engine.dispose()


@pytest.mark.parametrize("final_status", ["done", "failed"])
async def test_only_current_attempt_can_complete(report_dsn, final_status):
    """Проверить переходы после повторного захвата при живых объектах обеих сессий."""
    engine = create_async_engine(report_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner = uuid4()
    request = ReportExportRequest.model_validate(
        {"type": "grades", "params": {"offering_id": str(uuid4())}, "format": "pdf"}
    )
    now = datetime.now(UTC)
    try:
        async with sessions() as first_session, sessions() as second_session:
            first = ReportJobRepository(first_session)
            second = ReportJobRepository(second_session)
            queued = await first.enqueue(owner, request)
            original = await first.claim()
            assert original is queued
            job_id = queued.id
            original_token = original.claim_token
            async with sessions.begin() as clock_session:
                await clock_session.execute(
                    update(ReportJob)
                    .where(ReportJob.id == job_id)
                    .values(claimed_at=now - timedelta(hours=1))
                )
            retry = await second.claim()
            assert retry.id == job_id and retry.claim_token != original_token
            with pytest.raises(ValueError, match="не находится в обработке"):
                await first.finish(
                    job_id,
                    claim_token=original_token,
                    file_key="old.pdf",
                    expires_at=now + timedelta(hours=1),
                )
            with pytest.raises(ValueError, match="не находится в обработке"):
                await first.fail(retry.id, claim_token=original_token, error_code="old_error")
            async with sessions() as observer:
                actual = await observer.get(ReportJob, retry.id)
                assert (actual.status, actual.file_key, actual.expires_at, actual.error_code) == (
                    "running",
                    None,
                    None,
                    None,
                )
                assert actual.claim_token == retry.claim_token
            if final_status == "done":
                await second.finish(
                    retry.id, claim_token=retry.claim_token, file_key="current.pdf", expires_at=now
                )
            else:
                await second.fail(retry.id, claim_token=retry.claim_token, error_code="current_error")
            async with sessions() as observer:
                actual = await observer.get(ReportJob, retry.id)
                assert actual.status == final_status
                assert (actual.file_key, actual.expires_at, actual.error_code) == (
                    ("current.pdf", now, None) if final_status == "done" else (None, None, "current_error")
                )
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(ReportJob).where(ReportJob.owner_id == owner))
        await engine.dispose()
