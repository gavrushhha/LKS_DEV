"""Т5.1 на отдельном PostgreSQL и Redis: миграции, API, реальный TTL и отказы."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import delete, event, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.dictionary_cache import dictionary_cache_prefix, dictionary_search_key
from app.main import app
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.schemas.dictionaries import DictionarySearch

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


async def test_dictionaries_with_postgres_and_redis(monkeypatch):
    """Проверить полный путь Т2 → API → Redis без обращения к рабочим базам."""
    dsn = os.environ.get("LKS_T51_TEST_DSN", "")
    redis_dsn = os.environ.get("LKS_T51_TEST_REDIS_DSN", "")
    if not dsn or not redis_dsn:
        pytest.skip("Укажите отдельные LKS_T51_TEST_DSN и LKS_T51_TEST_REDIS_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Тест разрешён только в отдельной PostgreSQL БД с именем *_test")
    env = os.environ.copy()
    env["LKS_DB_DSN"] = dsn
    env["APP_ENV"] = "dev"
    await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True
    )
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            for model in (ScheduleGroup, ScheduleTeacher, ScheduleRoom, ScheduleDiscipline):
                await session.execute(delete(model))
            session.add_all(ScheduleGroup(source_id=str(i), title=f"ИОП-ИТ-24/{i}") for i in range(1, 406))
            session.add(ScheduleTeacher(source_id="1001", last_name="Тестовая", first_name="Запись"))
            session.add(ScheduleRoom(source_id="2001", title="Тестовая аудитория", number="101"))
            session.add_all(
                ScheduleDiscipline(source_id=str(i), title=f"Дисциплина {i}", user_code=f"CODE-{i}")
                for i in range(1, 406)
            )
            session.add(ScheduleDiscipline(source_id="500", title="История", user_code=None))
        monkeypatch.setattr(settings, "app_env", "dev")
        monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
        monkeypatch.setattr(settings, "redis_dsn", SecretStr(redis_dsn))
        monkeypatch.setattr(settings, "dictionary_db_schema", "education")
        monkeypatch.setattr(settings, "dictionary_cache_ttl_seconds", 1)
        prefix = dictionary_cache_prefix(dsn, "education")
        headers = {"Authorization": "Bearer integration-test"}
        async with app.router.lifespan_context(app):
            redis = app.state.redis
            queries = {"groups": "ит-24", "teachers": "Тестовая зап", "rooms": "101"}
            keys = {
                kind: dictionary_search_key(prefix, kind, DictionarySearch(q=q))
                for kind, q in queries.items()
            }
            await redis.delete(*keys.values())
            await redis.set("dictionaries:groups", "old mock", ex=60)
            reads = []

            def record_read(connection, cursor, statement, parameters, context, many):
                if statement.lstrip().upper().startswith("SELECT"):
                    reads.append(statement)

            event.listen(app.state.db.sync_engine, "before_cursor_execute", record_read)
            try:
                source = app.state.dictionary_service._repository._source
                async with source._sessions() as session:
                    assert await session.scalar(text("SHOW transaction_read_only")) == "on"
                    assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    first = {}
                    for kind, count in (("groups", 20), ("teachers", 1), ("rooms", 1)):
                        response = await client.get(
                            f"/api/v1/dictionaries/{kind}", params={"q": queries[kind]}, headers=headers
                        )
                        assert response.status_code == 200
                        first[kind] = response.json()
                        assert len(first[kind]) == count
                        assert all(item["source_system"] == "tandem" for item in first[kind])
                        assert all(isinstance(item["id"], str) for item in first[kind])
                        assert all("code" not in item for item in first[kind])
                        assert 0 <= await redis.ttl(keys[kind]) <= 1
                    before = len(reads)
                    for kind in first:
                        response = await client.get(
                            f"/api/v1/dictionaries/{kind}", params={"q": queries[kind]}, headers=headers
                        )
                        assert response.json() == first[kind]
                        assert response.headers["X-Results-Truncated"] == (
                            "true" if kind == "groups" else "false"
                        )
                    assert len(reads) == before
                    unauthorized = await client.get("/api/v1/dictionaries/groups")
                    assert unauthorized.status_code == 401
                    assert len(reads) == before

                    async with sessions.begin() as session:
                        await session.execute(
                            update(ScheduleGroup)
                            .where(ScheduleGroup.source_id == "1")
                            .values(title="Обновлено ИТ-24")
                        )
                    await asyncio.sleep(1.1)
                    refreshed = await client.get(
                        "/api/v1/dictionaries/groups", params={"q": queries["groups"]}, headers=headers
                    )
                    assert refreshed.status_code == 200
                    assert refreshed.json()[0]["name"] == "Обновлено ИТ-24"
                    assert len(reads) > before

                    await redis.set(keys["groups"], "broken-json", ex=60)
                    repaired = await client.get(
                        "/api/v1/dictionaries/groups", params={"q": queries["groups"]}, headers=headers
                    )
                    assert repaired.status_code == 200
                    assert repaired.json() == refreshed.json()

                    with monkeypatch.context() as patch:
                        patch.setattr(redis, "get", AsyncMock(side_effect=RedisConnectionError("test")))
                        patch.setattr(redis, "set", AsyncMock(side_effect=RedisConnectionError("test")))
                        fallback = await client.get(
                            "/api/v1/dictionaries/groups", params={"q": queries["groups"]}, headers=headers
                        )
                        assert fallback.status_code == 200
                        assert fallback.json() == refreshed.json()

                    by_code = await client.get(
                        "/api/v1/dictionaries/disciplines", params={"q": "  code-405  "}, headers=headers
                    )
                    assert [item["id"] for item in by_code.json()] == ["405"]
                    by_name = await client.get(
                        "/api/v1/dictionaries/disciplines", params={"q": "ИСТ"}, headers=headers
                    )
                    assert [item["id"] for item in by_name.json()] == ["500"]
                    assert "code" not in by_name.json()[0]
                    for query in ("%", "_", "' OR 1=1 --"):
                        literal = await client.get(
                            "/api/v1/dictionaries/disciplines", params={"q": query}, headers=headers
                        )
                        assert literal.json() == []
                    scales = await client.get(
                        "/api/v1/dictionaries/grading-scales", params={"q": "ная"}, headers=headers
                    )
                    assert scales.status_code == 200
                    assert len(scales.json()) == 2
                    nullable = next(scale for scale in scales.json() if scale["brs_thresholds"] is None)
                    assert "pass_value" in nullable
            finally:
                event.remove(app.state.db.sync_engine, "before_cursor_execute", record_read)
                await redis.delete(*keys.values(), "dictionaries:groups")
    finally:
        await engine.dispose()
