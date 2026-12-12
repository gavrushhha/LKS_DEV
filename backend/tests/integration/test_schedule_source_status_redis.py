"""Проверки статуса расписания с настоящим Redis."""

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis

from app.api.v1 import schedule as schedule_api
from app.core import schedule_source_status_store
from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_deps import get_schedule_service
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore
from app.main import app
from app.schemas.schedule import ScheduleList
from app.services import schedule_circuit_breaker
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_service import ScheduleService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("LKS_RUN_INTEGRATION") != "1", reason="Не запущен тестовый Redis"),
]


async def test_read_status_and_ignore_delayed_failure(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("1", "operator", ("operator", "methodist"))
    )
    key = f"test:schedule:source-status:{uuid4()}"
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    monkeypatch.setattr(schedule_source_status_store, "SOURCE_STATUS_KEY", key)
    now = datetime.now(UTC)
    data_as_of = now - timedelta(minutes=10)
    source = Mock()
    source.fetch = AsyncMock(return_value=ScheduleList(data_as_of=data_as_of))
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = None
    service = ScheduleService(source, cache, access_scope="test:status")
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)

    async with Redis.from_url(settings.redis_dsn.get_secret_value(), decode_responses=True) as redis:
        store = RedisScheduleSourceStatusStore(redis)
        monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)
        monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(store), raising=False)
        monkeypatch.setattr(app.state, "schedule_snapshots", AsyncMock(), raising=False)
        clock = Mock(wraps=datetime)
        clock.now.return_value = now
        monkeypatch.setattr(schedule_api, "datetime", clock)
        monkeypatch.setattr(schedule_circuit_breaker, "datetime", clock)
        status_url = "/api/v1/schedule/source-status"
        try:
            schedule = await client.get(
                "/api/v1/schedule?group_id=101&date_from=2027-02-01&date_to=2027-02-01",
                headers={"Authorization": "Bearer test"},
            )
            assert schedule.status_code == 200
            assert "data_as_of" not in schedule.json()

            initial = await client.get(status_url)
            assert initial.status_code == 200
            payload = initial.json()
            assert payload["lag_seconds"] == 600
            assert payload["is_stale"] is False
            assert "last_error" not in payload

            await store.record_failure(now - timedelta(seconds=1), "Запоздавший тайм-аут")
            await store.record_attempt(now - timedelta(seconds=2))
            await store.record_success(now - timedelta(seconds=3))
            assert (await client.get(status_url)).json() == payload

            await store.record_failure(now + timedelta(seconds=1), "Новая ошибка")
            await store.record_success(now + timedelta(microseconds=1), data_as_of=data_as_of)
            after_failure = (await client.get(status_url)).json()
            assert "last_error" not in after_failure
            assert (await store.load())["last_error"] == "Новая ошибка"
            assert datetime.fromisoformat(after_failure["last_success_at"]) == now + timedelta(microseconds=1)

            await store.record_success(now + timedelta(seconds=2))
            recovered = (await client.get(status_url)).json()
            assert "last_error" not in recovered
            assert "lag_seconds" not in recovered
            assert recovered["is_stale"] is True
            older = RedisScheduleSourceStatusStore(redis, key=key, attempted_at=now + timedelta(seconds=3))
            newer = RedisScheduleSourceStatusStore(redis, key=key, attempted_at=now + timedelta(seconds=4))
            await newer.record_attempt(now + timedelta(seconds=4))
            await newer.record_success(now + timedelta(seconds=6))
            await older.record_failure(now + timedelta(seconds=7), "Поздний сбой старого запуска")
            await older.record_success(now + timedelta(seconds=8))
            fields = await store.load()
            assert fields is not None
            assert "last_error" not in fields
            assert datetime.fromisoformat(fields["last_success_at"]) == now + timedelta(seconds=6)
        finally:
            await redis.delete(key)
