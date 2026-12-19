"""Проверка очереди отчётов на выделенной тестовой PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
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
