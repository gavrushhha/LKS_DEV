"""Проверки досрочного сброса и гонок на отдельном настоящем Redis."""

import asyncio
import os
from datetime import date
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.schedule_cache import ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key
from app.schemas.schedule import ScheduleList
from app.services.schedule_service import ScheduleService
from app.source.mock.schedule import MockScheduleSource

pytestmark = pytest.mark.integration


@pytest.fixture
async def cache_redis():
    """Подключиться только к явно разрешённому тестовому Redis."""
    if os.getenv("LKS_RUN_INTEGRATION") != "1" and not os.getenv("LKS_SCHEDULE_REDIS_TEST_URL"):
        pytest.skip("Не запущен отдельный тестовый Redis")
    redis = Redis.from_url(
        os.getenv("LKS_SCHEDULE_REDIS_TEST_URL", "redis://127.0.0.1:6379/15"),
        socket_timeout=1,
        socket_connect_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )
    try:
        yield redis
    finally:
        await redis.aclose()


def parameters():
    """Создать уникальную выборку, не пересекающуюся с данными других тестов."""
    return {
        "user_id": f"invalidation-{uuid4()}",
        "roles": ("methodist",),
        "access_scope": "test",
        "date_from": date(2026, 11, 30),
        "date_to": date(2026, 12, 1),
        "group_id": "1",
    }


async def test_invalidation_deletes_all_schedule_variants_only(cache_redis):
    """Сбросить разные выборки и сохранить резервные копии и справочники."""
    cache = ScheduleCache(cache_redis)
    query = parameters()
    keys = [
        build_schedule_cache_key(**query),
        build_schedule_cache_key(**(query | {"teacher_id": "2"})),
        build_schedule_cache_key(**(query | {"user_id": "another-user", "limit": 1})),
    ]
    snapshot_key, dictionary_key = f"snapshot:{keys[0]}", f"dictionaries:{uuid4()}"
    try:
        for key in keys:
            await cache.set(key, ScheduleList(), 60)
            assert await cache.get(key) == ScheduleList()
        await cache_redis.set(snapshot_key, b"reserved", ex=172800)
        await cache_redis.set(dictionary_key, b"dictionary", ex=60)
        assert await cache.invalidate_all()
        assert all([await cache_redis.exists(key) == 0 for key in keys])
        assert await cache_redis.get(snapshot_key) == b"reserved"
        assert await cache_redis.get(dictionary_key) == b"dictionary"
    finally:
        await cache_redis.delete(*keys, snapshot_key, dictionary_key)


async def test_partial_cleanup_still_rejects_previous_revision(cache_redis, monkeypatch):
    """Не читать старые данные, даже если физическое удаление прервалось."""
    cache = ScheduleCache(cache_redis)
    key = build_schedule_cache_key(**parameters())
    await cache.set(key, ScheduleList(), 60)

    async def interrupted_scan(**kwargs):
        yield b"schedule:v1:missing-test-key"
        raise RedisConnectionError("Обрыв во время очистки")

    monkeypatch.setattr(cache_redis, "scan_iter", interrupted_scan)
    try:
        assert not await cache.invalidate_all()
        assert await cache_redis.exists(key) == 1
        assert await cache.get(key) is None
    finally:
        await cache_redis.delete(key)


async def test_request_started_before_invalidation_cannot_restore_old_cache(cache_redis):
    """Не закэшировать ответ запроса, начавшегося до публикации нового снимка."""
    cache = ScheduleCache(cache_redis)
    query = parameters()
    key = build_schedule_cache_key(**query)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_fetch(**kwargs):
        started.set()
        await release.wait()
        return ScheduleList()

    source = Mock(spec=MockScheduleSource)
    source.fetch = AsyncMock(side_effect=slow_fetch)
    service = ScheduleService(source, cache)
    task = asyncio.create_task(service.get_schedule(**query))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert await cache.invalidate_all()
        release.set()
        assert await task == ScheduleList()
        assert await cache_redis.exists(key) == 0
        await service.get_schedule(**query)
        assert source.fetch.await_count == 2
        assert await cache_redis.exists(key) == 1
        assert await cache.get(key) == ScheduleList()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await cache_redis.delete(key)
