"""Проверка Т5.2 на PostgreSQL с большой таблицей формата Т2 и без Redis."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.main import app
from app.models.schedule_dictionary import ScheduleDiscipline
from scripts.seed_t52_test_disciplines import seed_test_disciplines

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


async def test_disciplines_postgres_without_redis(monkeypatch):
    """Проверить реальный SQL, коды Т2 и полную пагинацию на отдельной тестовой БД."""
    dsn = os.environ.get("LKS_T52_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную LKS_T52_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    env = os.environ.copy()
    env["APP_ENV"] = "dev"
    env["LKS_DB_DSN"] = dsn
    await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True
    )
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await seed_test_disciplines(sessions)
        async with engine.connect() as connection:
            indexes = set(
                await connection.scalars(
                    text(
                        "SELECT indexname FROM pg_indexes "
                        "WHERE schemaname = 'education' AND tablename = 'schedule_discipline'"
                    )
                )
            )
            assert {"ix_schedule_discipline_title_trgm", "ix_schedule_discipline_code_trgm"}.issubset(indexes)
        monkeypatch.setattr(settings, "app_env", "dev")
        monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
        monkeypatch.setattr(settings, "dictionary_db_schema", "education")
        # Поиск дисциплин не должен требовать работающего Redis.
        monkeypatch.setattr(settings, "redis_dsn", SecretStr("redis://127.0.0.1:1/0"))
        headers = {"Authorization": "Bearer integration-test"}
        async with app.router.lifespan_context(app):
            async with app.state.dictionary_sessions() as session:
                assert await session.scalar(text("SHOW transaction_read_only")) == "on"
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                first = await client.get("/api/v1/dictionaries/disciplines", headers=headers)
                assert first.status_code == 200
                assert len(first.json()) == 50
                assert first.headers["X-Next-Cursor"] == "50"
                assert first.json()[0]["code"] == "1"
                assert all(row["source_system"] == "tandem" for row in first.json())
                invalid = await client.get(
                    "/api/v1/dictionaries/disciplines", params={"q": "мат\x00ематика"}, headers=headers
                )
                assert invalid.status_code == 400
                assert invalid.json()["code"] == "validation_error"
                for query, expected in [
                    (" user-4 ", "10001"),
                    ("ист", "10001"),
                    ("9876", "9876"),
                    ("%", "10002"),
                    ("_", "10002"),
                    ("/", "10002"),
                    ("\\", "10002"),
                ]:
                    response = await client.get(
                        "/api/v1/dictionaries/disciplines", params={"q": query}, headers=headers
                    )
                    assert response.status_code == 200
                    assert expected in {row["id"] for row in response.json()}
                    if expected == "10002":
                        assert response.json()[0]["code"] == "A_%/\\B"
                hidden = await client.get(
                    "/api/v1/dictionaries/disciplines", params={"q": "secondary"}, headers=headers
                )
                assert hidden.json() == []
                no_code = await client.get(
                    "/api/v1/dictionaries/disciplines", params={"q": "Без кода"}, headers=headers
                )
                assert no_code.json()[0]["id"] == "10003"
                assert "code" not in no_code.json()[0]
                parallel = await asyncio.gather(
                    *(
                        client.get("/api/v1/dictionaries/disciplines", params={"q": query}, headers=headers)
                        for query in ("9876", "user-4", "ист", "9876", "user-4", "ист")
                    )
                )
                for response, expected in zip(parallel, ("9876", "10001", "10001") * 2, strict=True):
                    assert response.status_code == 200
                    assert [row["id"] for row in response.json()] == [expected]
                ids = []
                cursor = None
                while True:
                    params = {"limit": "200"}
                    if cursor is not None:
                        params["after_id"] = cursor
                    page = await client.get(
                        "/api/v1/dictionaries/disciplines", params=params, headers=headers
                    )
                    assert page.status_code == 200
                    assert len(page.json()) <= 200
                    ids.extend(row["id"] for row in page.json())
                    cursor = page.headers.get("X-Next-Cursor")
                    if cursor is None:
                        break
                assert ids == [str(i) for i in range(1, 10_004)]

                # Многостраничная пагинация с непустым q на PostgreSQL.
                filtered_ids = []
                filtered_cursor = None
                while True:
                    filtered_params = {"q": "Дисциплина 1", "limit": "200"}
                    if filtered_cursor is not None:
                        filtered_params["after_id"] = filtered_cursor
                    filtered_page = await client.get(
                        "/api/v1/dictionaries/disciplines", params=filtered_params, headers=headers
                    )
                    assert filtered_page.status_code == 200
                    filtered_ids.extend(row["id"] for row in filtered_page.json())
                    filtered_cursor = filtered_page.headers.get("X-Next-Cursor")
                    if filtered_cursor is None:
                        break
                assert filtered_ids == [
                    str(i) for i in range(1, 10_001) if f"Дисциплина {i}".startswith("Дисциплина 1")
                ]

                # Настоящая блокировка SQL: проверить таймаут, отмену и повторное использование пула.
                async with engine.begin() as blocker:
                    await blocker.execute(
                        text("LOCK TABLE education.schedule_discipline IN ACCESS EXCLUSIVE MODE")
                    )
                    with monkeypatch.context() as patch:
                        patch.setattr(settings, "dictionary_source_timeout_seconds", 0.05)
                        stalled = await client.get("/api/v1/dictionaries/disciplines", headers=headers)
                    assert stalled.status_code == 503
                    assert stalled.json()["code"] == "schedule_source_unavailable"
                recovered = await client.get("/api/v1/dictionaries/disciplines", headers=headers)
                assert recovered.status_code == 200 and len(recovered.json()) == 50

                unavailable = create_async_engine(url.set(port=1), connect_args={"timeout": 0.25})
                original_sessions = app.state.dictionary_sessions
                try:
                    app.state.dictionary_sessions = async_sessionmaker(unavailable)
                    refused = await client.get("/api/v1/dictionaries/disciplines", headers=headers)
                    assert refused.status_code == 503
                    assert refused.json()["code"] == "schedule_source_unavailable"
                    assert refused.headers["content-type"] == "application/problem+json"
                finally:
                    app.state.dictionary_sessions = original_sessions
                    await unavailable.dispose()

                # Отсутствующая схема/миграция должна давать контролируемую ошибку без сырого SQL.
                try:
                    missing = engine.execution_options(
                        schema_translate_map={"education": "missing_t52_audit"}
                    )
                    app.state.dictionary_sessions = async_sessionmaker(missing)
                    absent = await client.get("/api/v1/dictionaries/disciplines", headers=headers)
                finally:
                    app.state.dictionary_sessions = original_sessions
                assert absent.status_code == 503
                assert absent.json()["code"] == "schedule_source_unavailable"
                assert "missing_t52_audit" not in absent.text
                recovered = await client.get("/api/v1/dictionaries/disciplines", headers=headers)
                assert recovered.status_code == 200 and len(recovered.json()) == 50
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(ScheduleDiscipline))
        await engine.dispose()
