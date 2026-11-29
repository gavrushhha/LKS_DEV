"""Проверка жизненного цикла ресурсов расписания."""

from unittest.mock import AsyncMock, patch

from fastapi import FastAPI

from app.core.schedule_snapshot_store import RedisScheduleSnapshotStore
from app.main import lifespan
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker


async def test_schedule_resources_are_scoped_to_app_lifespan() -> None:
    """Каждый запуск создаёт свои ресурсы и закрывает Redis при остановке."""
    app = FastAPI()
    with patch("app.main.Redis.from_url") as open_redis:
        redis = open_redis.return_value
        redis.aclose = AsyncMock()

        async with lifespan(app):
            first_breaker = app.state.schedule_breaker
            first_snapshots = app.state.schedule_snapshots
            assert isinstance(first_breaker, ScheduleCircuitBreaker)
            assert isinstance(first_snapshots, RedisScheduleSnapshotStore)
            assert app.state.redis is redis
            redis.aclose.assert_not_awaited()

        redis.aclose.assert_awaited_once()

        async with lifespan(app):
            assert app.state.schedule_breaker is not first_breaker
            assert app.state.schedule_snapshots is not first_snapshots
            assert isinstance(app.state.schedule_breaker, ScheduleCircuitBreaker)
            assert isinstance(app.state.schedule_snapshots, RedisScheduleSnapshotStore)

        assert open_redis.call_count == 2
        assert redis.aclose.await_count == 2
