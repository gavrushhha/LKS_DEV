"""Т5.1: API, кэш и восстановление после сбоев без внешнего Redis."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.dictionary_cache import dictionary_search_key
from app.core.dictionary_deps import get_dictionary_service
from app.main import app
from app.repositories.dictionary_repository import DictionaryRepository
from app.schemas.dictionaries import DictionaryItem, DictionaryKind, DictionaryResult, DictionarySearch
from app.services.dictionary_service import DictionaryService
from app.source.mock.dictionaries import MockDictionarySource

KINDS: tuple[DictionaryKind, ...] = ("groups", "teachers", "rooms")
SEARCH = DictionarySearch(q="Тестов")
Result = DictionaryResult[DictionaryItem]


class CountingSource(MockDictionarySource):
    def __init__(self) -> None:
        self.calls: list[DictionaryKind] = []
        self.fail = False

    async def fetch(self, kind: DictionaryKind, search: DictionarySearch) -> Result:
        self.calls.append(kind)
        if self.fail:
            raise RuntimeError("source unavailable")
        return await super().fetch(kind, search)


class MemoryCache:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expires: dict[str, int] = {}
        self.now = 0
        self.read_error = False
        self.write_error = False
        self.writes: list[tuple[str, int]] = []

    async def read(self, key: str) -> str | None:
        if self.read_error:
            raise RedisConnectionError("test read failure")
        if key in self.expires and self.now >= self.expires[key]:
            self.values.pop(key, None)
        return self.values.get(key)

    async def write(self, key: str, payload: str, ttl: int) -> None:
        if self.write_error:
            raise RedisConnectionError("test write failure")
        self.values[key] = payload
        self.expires[key] = self.now + ttl
        self.writes.append((key, ttl))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "scenario",
    ["miss", "hit", "redis_down", "write_error", "bad_json", "bad_id", "bad_name"],
)
async def test_dictionary_api_cache(client: AsyncClient, kind: DictionaryKind, scenario: str) -> None:
    source = CountingSource()
    cache = MemoryCache()
    key = dictionary_search_key("dictionaries:v3:tandem", kind, SEARCH)
    expected = await MockDictionarySource().fetch(kind, SEARCH)
    if scenario == "hit":
        # Другое корректное имя доказывает, что вернулся именно кэш.
        cached_items = [item.model_copy(update={"name": "Из кэша"}) for item in expected.items]
        expected = Result(items=cached_items, truncated=False)
        cache.values[key] = expected.model_dump_json()
    elif scenario == "redis_down":
        cache.read_error = cache.write_error = True
    elif scenario == "write_error":
        cache.write_error = True
    elif scenario == "bad_json":
        cache.values[key] = "broken-json"
    elif scenario in ("bad_id", "bad_name"):
        record = expected.items[0].model_dump(mode="json")
        record["id" if scenario == "bad_id" else "name"] = "bad-id" if scenario == "bad_id" else 123
        cache.values[key] = json.dumps({"items": [record], "truncated": False})

    service = DictionaryService(DictionaryRepository(source), cache, ttl=60)
    app.dependency_overrides[get_dictionary_service] = lambda: service
    try:
        response = await client.get(
            f"/api/v1/dictionaries/{kind}", params={"q": SEARCH.q}, headers={"Authorization": "Bearer test"}
        )
    finally:
        app.dependency_overrides.pop(get_dictionary_service, None)

    assert response.status_code == 200
    assert response.json() == [item.model_dump(mode="json") for item in expected.items]
    assert source.calls == ([] if scenario == "hit" else [kind])
    if scenario not in ("hit", "redis_down", "write_error"):
        assert cache.writes == [(key, 60)]
        assert Result.model_validate_json(cache.values[key]) == expected


@pytest.mark.parametrize("kind", KINDS)
async def test_dictionary_omits_missing_code(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, kind: DictionaryKind
) -> None:
    source = MockDictionarySource()
    item = (await source.fetch(kind, SEARCH)).items[0]
    record = item.model_dump(mode="json")
    without_code = {key: value for key, value in record.items() if key != "code"}
    without_code["extra"] = {"building": None}
    fetch = AsyncMock(
        return_value=Result(
            truncated=False,
            items=[
                DictionaryItem.model_validate(without_code),
                DictionaryItem.model_validate({**without_code, "code": None}),
                item,
            ],
        ),
    )
    monkeypatch.setattr(source, "fetch", fetch)
    service = DictionaryService(DictionaryRepository(source), MemoryCache(), ttl=60)
    monkeypatch.setitem(app.dependency_overrides, get_dictionary_service, lambda: service)

    for _ in range(2):
        response = await client.get(
            f"/api/v1/dictionaries/{kind}", params={"q": SEARCH.q}, headers={"Authorization": "Bearer test"}
        )
        assert response.status_code == 200
        assert response.json() == [without_code, without_code, record]
    fetch.assert_awaited_once_with(kind, SEARCH)


async def test_cache_keys_and_expiration() -> None:
    source = CountingSource()
    cache = MemoryCache()
    service = DictionaryService(DictionaryRepository(source), cache, ttl=60)
    for kind in KINDS:
        assert await service.list_items(kind, SEARCH)
    assert set(cache.values) == {
        dictionary_search_key("dictionaries:v3:tandem", kind, SEARCH) for kind in KINDS
    }
    assert source.calls == list(KINDS)

    cache.now = 59
    for kind in KINDS:
        await service.list_items(kind, SEARCH)
    assert source.calls == list(KINDS)
    assert len(cache.writes) == 3

    cache.now = 60
    for kind in KINDS:
        await service.list_items(kind, SEARCH)
    assert source.calls == list(KINDS) * 2
    assert len(cache.writes) == 6


async def test_source_error_is_not_hidden() -> None:
    source = CountingSource()
    source.fail = True
    service = DictionaryService(DictionaryRepository(source), MemoryCache(), ttl=60)
    with pytest.raises(RuntimeError, match="source unavailable"):
        await service.list_items("groups", SEARCH)


async def test_concurrent_cache_miss_reads_source_once() -> None:
    """Параллельные запросы при пустом кэше не должны создавать лавину запросов в БД."""
    expected = await MockDictionarySource().fetch("groups", SEARCH)
    calls = 0

    class SlowSource(MockDictionarySource):
        async def fetch(self, kind: DictionaryKind, search: DictionarySearch) -> Result:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return expected

    cache = MemoryCache()
    service = DictionaryService(DictionaryRepository(SlowSource()), cache, ttl=60)
    results = await asyncio.gather(*(service.list_items("groups", SEARCH) for _ in range(10)))
    assert calls == 1
    assert len(cache.writes) == 1
    assert all(result == expected for result in results)


async def test_concurrent_searches_share_only_the_same_cache_key() -> None:
    """Запустить разные поиски одновременно и объединить запросы с одним ключом."""
    searches = (SEARCH, DictionarySearch(q="группа 1"), DictionarySearch(q=SEARCH.q, limit=1))
    started = asyncio.Barrier(len(searches))
    calls: list[DictionarySearch] = []

    class ConcurrentSource(MockDictionarySource):
        async def fetch(self, kind: DictionaryKind, search: DictionarySearch) -> Result:
            """Дождаться запуска всех независимых запросов до возврата первой выборки."""
            calls.append(search)
            await started.wait()
            return await super().fetch(kind, search)

    service = DictionaryService(DictionaryRepository(ConcurrentSource()), MemoryCache(), ttl=60)
    async with asyncio.timeout(2):
        results = await asyncio.gather(
            *(service.list_items("groups", query) for query in (*searches, DictionarySearch(q=" Тестов ")))
        )
    assert len(calls) == len(searches) and set(calls) == set(searches)
    assert results[0] == results[3]
    assert [len(result.items) for result in results] == [2, 1, 1, 2]
    assert not service._locks


def test_dictionary_openapi() -> None:
    schema = app.openapi()
    for kind, operation_id in zip(KINDS, ("listGroups", "listTeachers", "listRooms"), strict=True):
        operation = schema["paths"][f"/api/v1/dictionaries/{kind}"]["get"]
        assert operation["operationId"] == operation_id
        response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert response_schema["items"]["$ref"] == "#/components/schemas/DictionaryItem"
    item = schema["components"]["schemas"]["DictionaryItem"]
    assert item["properties"]["id"]["type"] == "string"
    assert "format" not in item["properties"]["id"]
    assert "pattern" in item["properties"]["id"]
    assert item["properties"]["name"]["type"] == "string"
    code = item["properties"]["code"]
    assert code["type"] == "string"
    assert "default" not in code
    assert "code" not in item["required"]
