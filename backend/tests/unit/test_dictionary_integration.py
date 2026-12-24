"""Проверки подключения Т5.1 к ресурсам приложения и контракту Т2."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from pydantic import ValidationError
from redis.asyncio import Redis
from starlette.requests import Request

from app.core.dictionary_cache import RedisDictionaryCache, dictionary_cache_prefix
from app.core.dictionary_deps import get_dictionary_service
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.main import app, lifespan
from app.repositories.dictionary_repository import DictionaryRepository
from app.schemas.dictionaries import DictionaryItem, DictionaryResult, DictionarySearch
from app.services.dictionary_service import DictionaryService

BACKEND = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("kind", ["groups", "teachers", "rooms"])
@pytest.mark.parametrize("authorization", [None, "Basic test", "Bearer "])
async def test_auth_is_checked_before_dictionary_reads(client, monkeypatch, kind, authorization):
    service = Mock(spec=DictionaryService)
    service.list_items = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_dictionary_service, lambda: service)
    headers = {"Authorization": authorization} if authorization is not None else {}
    response = await client.get(f"/api/v1/dictionaries/{kind}", headers=headers)
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["trace_id"]
    service.list_items.assert_not_awaited()


@pytest.mark.parametrize("kind", ["groups", "teachers", "rooms"])
async def test_database_failure_is_problem_json(client, monkeypatch, kind):
    source = Mock()
    source.fetch = AsyncMock(side_effect=ApiError(503, "schedule_source_unavailable", "Тестовый отказ"))
    cache = Mock()
    cache.read = AsyncMock(return_value=None)
    cache.write = AsyncMock()
    service = DictionaryService(DictionaryRepository(source), cache, 60)
    monkeypatch.setitem(app.dependency_overrides, get_dictionary_service, lambda: service)
    response = await client.get(
        f"/api/v1/dictionaries/{kind}", params={"q": "ИОП"}, headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    assert response.json()["trace_id"]
    cache.write.assert_not_awaited()


async def test_old_mock_cache_is_ignored():
    source = Mock()
    item = DictionaryItem(id="1806179651563067007", name="ИОП-ИТ-24/1", source_system="tandem")
    source.fetch = AsyncMock(return_value=DictionaryResult(items=[item], truncated=False))
    cache = Mock()
    cache.read = AsyncMock(side_effect=lambda key: "old mock" if key == "dictionaries:groups" else None)
    cache.write = AsyncMock()
    result = await DictionaryService(DictionaryRepository(source), cache, 60).list_items(
        "groups", DictionarySearch(q="ИОП")
    )
    assert result.items == [item]
    source.fetch.assert_awaited_once()
    assert cache.read.await_args.args[0] != "dictionaries:groups"


async def test_wrong_source_in_new_cache_is_replaced():
    item = DictionaryItem(id="1", name="ИОП-ИТ-24/1", source_system="tandem")
    source = Mock()
    source.fetch = AsyncMock(return_value=DictionaryResult(items=[item], truncated=False))
    cache = Mock()
    cache.read = AsyncMock(
        return_value=json.dumps(
            {"items": [{"id": "1", "name": "mock", "source_system": "mock"}], "truncated": False}
        )
    )
    cache.write = AsyncMock()
    service = DictionaryService(DictionaryRepository(source), cache, 60, source_system="tandem")
    assert (await service.list_items("groups", DictionarySearch(q="ИОП"))).items == [item]
    source.fetch.assert_awaited_once()
    cache.write.assert_awaited_once()


@pytest.mark.parametrize("payload", [b"[1]", "[1]", None])
async def test_cache_supports_shared_redis_bytes_and_strings(payload):
    redis = Mock(spec=Redis)
    redis.get = AsyncMock(return_value=payload)
    assert await RedisDictionaryCache(redis).read("test") == ("[1]" if payload is not None else None)


@pytest.mark.parametrize("bad_id", [123, "", "bad-id", "0", "-1", "9223372036854775808"])
def test_dictionary_rejects_invalid_source_id(bad_id):
    with pytest.raises(ValidationError):
        DictionaryItem(id=bad_id, name="ИОП-ИТ-24/1", source_system="tandem")


def test_contract_accepts_t2_id_and_preserves_demo_uuid():
    item = app.openapi()["components"]["schemas"]["DictionaryItem"]
    assert item["properties"]["id"]["type"] == "string"
    assert "format" not in item["properties"]["id"]
    for path in (
        BACKEND / "openapi/openapi.yaml",
        BACKEND.parent / "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    ):
        contract = yaml.safe_load(path.read_text(encoding="utf-8"))
        expected = contract["components"]["schemas"]["DictionaryItem"]
        assert expected["properties"]["id"]["pattern"] == item["properties"]["id"]["pattern"]
    for kind in ("groups", "teachers", "rooms"):
        operation = app.openapi()["paths"][f"/api/v1/dictionaries/{kind}"]["get"]
        assert {"bearerAuth": []} in operation["security"]


def test_cache_scope_separates_databases_and_schemas_without_exposing_secrets():
    first = dictionary_cache_prefix("postgresql+asyncpg://u:secret@localhost/one", "education")
    assert first == dictionary_cache_prefix("postgresql+asyncpg://u:changed@localhost/one", "education")
    assert first != dictionary_cache_prefix("postgresql+asyncpg://u:secret@localhost/two", "education")
    assert first != dictionary_cache_prefix("postgresql+asyncpg://u:secret@localhost/one", "public")
    assert "secret" not in first and "localhost" not in first


def test_t2_and_t5_migrations_have_single_head():
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    revisions = ScriptDirectory.from_config(config)
    assert len(revisions.get_heads()) == 1
    assert revisions.get_revision("20261207_01").down_revision == "20261212_02"
    assert revisions.get_revision("20261212_02").down_revision == "20261212_01"
    assert revisions.get_revision("20261212_01").down_revision == "20261208_01"
    assert revisions.get_revision("20261203_01").down_revision == "20261130_01"
    assert revisions.get_revision("20261130_01").down_revision == "7b44e6b809df"
    assert revisions.get_revision("7b44e6b809df").down_revision == "20261127_01"


async def test_lifespan_reuses_pool_and_dictionary_service(monkeypatch):
    redis = Mock(spec=Redis)
    redis.aclose = AsyncMock()
    factory = Mock(return_value=redis)
    monkeypatch.setattr("app.main.Redis.from_url", factory)
    application = FastAPI()
    request = Request({"type": "http", "app": application})
    async with lifespan(application):
        service = await get_dictionary_service(request)
        assert service is await get_dictionary_service(request)
        assert service is application.state.dictionary_service
        assert factory.call_count == 1
        async for session in get_lks_session(request):
            assert session.bind is application.state.db
    redis.aclose.assert_awaited_once()


async def test_missing_lifespan_returns_controlled_error():
    request = Request({"type": "http", "app": FastAPI()})
    with pytest.raises(ApiError) as exc:
        await get_dictionary_service(request)
    assert exc.value.status_code == 503
