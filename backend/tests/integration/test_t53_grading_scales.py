"""Т5.3 на отдельной PostgreSQL: миграции Т2/Т5, общий пул Т1 и ошибки источника."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.main import app
from scripts.seed_grading_scales import seed_grading_scales

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]
ENDPOINT = "/api/v1/dictionaries/grading-scales"


async def test_grading_scales_postgres(monkeypatch):
    """Проверить настоящий HTTP-путь чтения шкал без подмены зависимостей."""
    dsn = os.environ.get("LKS_T53_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную LKS_T53_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    env = os.environ.copy()
    env.update(APP_ENV="dev", LKS_DB_DSN=dsn)
    # Повторное применение общей цепочки сохраняет данные уже применённых миграций.
    for _ in range(2):
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env=env,
            check=True,
        )
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
    monkeypatch.setattr(settings, "redis_dsn", SecretStr("redis://127.0.0.1:1/0"))
    monkeypatch.setattr(settings, "tandem_db_dsn", SecretStr(""))
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    test_scale_id = uuid4()
    delete_test_scale = text("DELETE FROM education.grading_scale WHERE id = :id")
    try:
        async with engine.connect() as connection:
            for table in ("grading_scale", "schedule_discipline", "schedule_snapshot"):
                assert await connection.scalar(
                    text("SELECT to_regclass(:table)"), {"table": f"education.{table}"}
                )
        async with sessions.begin() as session:
            await seed_grading_scales(session)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get(ENDPOINT)).status_code == 401
                headers = {"Authorization": "Bearer t53-integration"}
                response = await client.get(ENDPOINT, headers=headers)
                assert response.status_code == 200
                scales = response.json()
                assert len(scales) == 2
                assert any(scale["brs_thresholds"] is None for scale in scales)
                assert any(scale["brs_thresholds"] for scale in scales)
                # Незаполненные поля ЛКС сохраняются в JSON как null.
                async with engine.begin() as connection:
                    await connection.execute(
                        text(
                            'INSERT INTO education.grading_scale (id, name, "values") '
                            "VALUES (:id, 'Без порогов', ARRAY['Да'])"
                        ),
                        {"id": test_scale_id},
                    )
                response = await client.get(ENDPOINT, headers=headers)
                assert response.status_code == 200
                optional = next(scale for scale in response.json() if scale["id"] == str(test_scale_id))
                assert optional["pass_value"] is None and optional["brs_thresholds"] is None
                # JSONB допускает строки Infinity, которые нельзя выдавать как JSON-число.
                async with engine.begin() as connection:
                    await connection.execute(
                        text(
                            "UPDATE education.grading_scale SET brs_thresholds = "
                            '\'[ {"min_points": "Infinity", "grade": "Да"} ]\'::jsonb '
                            "WHERE id = :id"
                        ),
                        {"id": test_scale_id},
                    )
                invalid = await client.get(ENDPOINT, headers=headers)
                assert invalid.status_code == 503
                assert invalid.json()["code"] == "schedule_source_unavailable"
                assert invalid.json()["trace_id"]
                assert invalid.headers["content-type"] == "application/problem+json"
                async with engine.begin() as connection:
                    await connection.execute(delete_test_scale, {"id": test_scale_id})
                # Блокировка проверяет реальную отмену SQL и восстановление общего пула.
                async with engine.begin() as blocker:
                    await blocker.execute(text("LOCK TABLE education.grading_scale IN ACCESS EXCLUSIVE MODE"))
                    with monkeypatch.context() as patch:
                        patch.setattr(settings, "dictionary_source_timeout_seconds", 0.05)
                        stalled = await client.get(ENDPOINT, headers=headers)
                    assert stalled.status_code == 503
                    assert stalled.json()["code"] == "schedule_source_unavailable"
                recovered = await client.get(ENDPOINT, headers=headers)
                assert recovered.status_code == 200 and recovered.json() == scales
    finally:
        try:
            async with engine.begin() as connection:
                await connection.execute(delete_test_scale, {"id": test_scale_id})
        finally:
            await engine.dispose()
