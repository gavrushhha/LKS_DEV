"""Проверка истечения TTL расписания на настоящем Redis."""

import asyncio
import os
from datetime import date
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from app.core.errors import ApiError
from app.core.schedule_cache import SCHEDULE_CACHE_REVISION_KEY, ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key
from app.services.bell_schedule_service import BellScheduleResult, BellScheduleService, catalog_from_intervals
from app.services.schedule_service import ScheduleService
from app.source.mock.schedule import GROUP_101_ID, MockScheduleSource


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("LKS_RUN_INTEGRATION") != "1" and not os.getenv("LKS_SCHEDULE_REDIS_TEST_URL"),
    reason="Не запущен тестовый Redis",
)
async def test_live_redis_ttl_hit_expiry_and_invalidation() -> None:
    """Проверить EX 60, реальное истечение сокращённого TTL и удаление выборки."""
    redis = Redis.from_url(
        os.getenv("LKS_SCHEDULE_REDIS_TEST_URL", "redis://127.0.0.1:6379/15"),
        socket_timeout=1,
        socket_connect_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )
    user_id = f"schedule-test-{uuid4()}"
    parameters = {
        "user_id": user_id,
        "roles": ("methodist",),
        "access_scope": "dev:mock:all:v1",
        "date_from": date(2026, 11, 30),
        "date_to": date(2026, 12, 7),
        "group_id": GROUP_101_ID,
    }
    key = build_schedule_cache_key(**parameters)
    source = Mock(spec=MockScheduleSource)
    source.fetch = AsyncMock(wraps=MockScheduleSource().fetch)
    cache = ScheduleCache(redis)
    service = ScheduleService(source, cache)
    try:
        first = await service.get_schedule(**parameters)
        assert 0 < await redis.ttl(key) <= 60
        for _ in range(9):
            assert await service.get_schedule(**parameters) == first
        assert source.fetch.await_count == 1
        assert await cache.invalidate(key)
        assert await redis.exists(key) == 0
        # Ускорение проверки: тот же путь EX и чтения, но TTL — одна секунда.
        service = ScheduleService(source, cache, ttl_seconds=1)
        second = await service.get_schedule(**parameters)
        assert 0 < await redis.pttl(key) <= 1000
        assert await service.get_schedule(**parameters) == second
        assert source.fetch.await_count == 2
        await asyncio.sleep(1.1)
        assert await redis.ttl(key) == -2
        third = await service.get_schedule(**parameters)
        assert source.fetch.await_count == 3
        assert third.items[0].source.fetched_at != second.items[0].source.fetched_at
        await redis.set(key, b"{bad-json}", ex=60)
        assert (await service.get_schedule(**parameters)).items
        assert source.fetch.await_count == 4
    finally:
        await redis.delete(key)
        await redis.aclose()


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("LKS_RUN_INTEGRATION") != "1" and not os.getenv("LKS_SCHEDULE_REDIS_TEST_URL"),
    reason="Не запущен тестовый Redis",
)
async def test_bell_backup_is_not_overwritten_by_old_generation() -> None:
    """Сохранить новый резерв после завершения чтения старого поколения."""
    started, resume = asyncio.Event(), asyncio.Event()
    outdated = BellScheduleResult(catalog_from_intervals([(1, "09:00", "10:30")]))
    current = BellScheduleResult(catalog_from_intervals([(2, "10:40", "12:10")]))

    async def read_old() -> BellScheduleResult:
        started.set()
        await resume.wait()
        return outdated

    async with Redis.from_url(
        os.getenv("LKS_SCHEDULE_REDIS_TEST_URL", "redis://127.0.0.1:6379/15"),
        socket_timeout=1,
        socket_connect_timeout=1,
    ) as redis:
        delayed = Mock(fetch_bells=AsyncMock(side_effect=read_old))
        source = Mock(fetch_bells=AsyncMock(return_value=current))
        scope = f"bell-race-test:{uuid4()}"
        old_service = BellScheduleService(delayed, redis, scope=scope)
        service = BellScheduleService(source, redis, scope=scope)
        pending = asyncio.create_task(old_service.read())
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            await redis.incr(SCHEDULE_CACHE_REVISION_KEY)
            assert await service.read() == current
            resume.set()
            assert await pending == outdated

            await redis.delete(service._key)
            source.fetch_bells.side_effect = ApiError(503, "schedule_source_unavailable", "Тестовый сбой")
            backup = await service.read()
            assert backup.is_stale and backup.schedules == current.schedules
        finally:
            resume.set()
            await asyncio.gather(pending, return_exceptions=True)
            await redis.delete(service._key, "snapshot:" + service._key)
