"""Проверка жизненного цикла ресурсов расписания."""

from unittest.mock import patch

from fastapi import FastAPI

from app.core.schedule_snapshot_store import RedisScheduleSnapshotStore
from app.main import lifespan
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker


async def test_schedule_resources_are_scoped_to_app_lifespan() -> None:
    """Каждый запуск получает свой circuit breaker и освобождает Redis при остановке."""
    app = FastAPI()
    with patch("app.main.Redis.from_url") as open_redis:
        redis_context = open_redis.return_value
        async with lifespan(app):
            first_breaker = app.state.schedule_breaker
            assert isinstance(first_breaker, ScheduleCircuitBreaker)
            assert isinstance(app.state.schedule_snapshots, RedisScheduleSnapshotStore)
            redis_context.__aexit__.assert_not_awaited()

        redis_context.__aexit__.assert_awaited_once()
        async with lifespan(app):
            assert app.state.schedule_breaker is not first_breaker
