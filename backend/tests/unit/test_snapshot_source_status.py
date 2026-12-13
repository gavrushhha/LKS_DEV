"""Публикация снимка определяет свежесть независимо от HTTP-чтений."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore
from app.main import app, lifespan
from app.models.schedule_snapshot import ActiveScheduleSnapshot, ScheduleSnapshot
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.schedule import ScheduleList
from app.services.snapshot_source_status import read_snapshot_source_status


@pytest.mark.parametrize("age", [timedelta(hours=24), timedelta(hours=24, microseconds=1)])
async def test_publication_age_controls_staleness(age: timedelta, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    now = datetime(2026, 11, 29, tzinfo=UTC)
    published = now - age
    repository = AsyncMock(spec=ScheduleRepository)
    repository.read_publication_time.return_value = published
    fields = {"last_attempt_at": now.isoformat(), "last_error": "Сбой синхронизации"}
    status = await read_snapshot_source_status(repository, fields, now=now)
    assert status.last_success_at == published
    assert status.last_attempt_at == now
    assert status.last_error == fields["last_error"]
    assert status.lag_seconds == int(age.total_seconds())
    assert status.is_stale == (age > timedelta(hours=24))
    assert "last_success_at" not in fields


@pytest.mark.parametrize("unavailable", [False, True])
async def test_unknown_publication_is_stale(unavailable: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    repository = AsyncMock(spec=ScheduleRepository)
    repository.read_publication_time.return_value = None
    if unavailable:
        repository.read_publication_time.side_effect = ConnectionError("БД ЛКС недоступна")
    now = datetime.now(UTC)
    status = await read_snapshot_source_status(repository, None, now=now)
    assert status.is_stale is True
    assert status.lag_seconds is None
    assert status.last_success_at is None


async def test_status_poll_is_read_only(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("1", "operator", ("operator",))
    )
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    repository = AsyncMock(spec=ScheduleRepository)
    repository.read_publication_time.return_value = datetime.now(UTC) - timedelta(hours=25)
    store = AsyncMock(spec=RedisScheduleSourceStatusStore)
    store.load.return_value = {}
    monkeypatch.setattr(app.state, "schedule_status_repository", repository, raising=False)
    monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)
    for _ in range(2):
        response = await client.get("/api/v1/schedule/source-status")
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["is_stale"] is True
        assert "last_attempt_at" not in response.json()
    store.record_attempt.assert_not_awaited()
    store.record_success.assert_not_awaited()
    store.record_failure.assert_not_awaited()


async def test_lks_breaker_never_writes_tandem_status() -> None:
    application = FastAPI()
    with patch("app.main.Redis.from_url") as open_redis:
        redis = open_redis.return_value
        redis.aclose = AsyncMock()
        async with lifespan(application):
            breaker = application.state.schedule_breaker
            assert await breaker.read(AsyncMock(return_value=ScheduleList())) == ScheduleList()
            source = AsyncMock(side_effect=ConnectionError("БД ЛКС недоступна"))
            for _ in range(2):
                with pytest.raises(ConnectionError):
                    await breaker.read(source)
            source.assert_awaited_once()
            redis.eval.assert_not_called()
            # Старый статус HTTP-чтения не используется для синхронизации.
            redis.hgetall = AsyncMock(return_value={})
            await application.state.schedule_source_status.load()
            redis.hgetall.assert_awaited_once_with(f"schedule:sync-source-status:v1:{settings.tandem_mode}")


async def test_publication_comes_only_from_active_all() -> None:
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )
    ScheduleSnapshot.__table__.create(engine)
    ActiveScheduleSnapshot.__table__.create(engine)
    published = datetime(2026, 11, 28, 12)
    with Session(engine) as session:
        async_session = AsyncMock()
        async_session.__aenter__.return_value.scalar.side_effect = session.scalar
        repository = ScheduleRepository(Mock(return_value=async_session))
        assert await repository.read_publication_time() is None
        for i, (scope, active, status) in enumerate(
            [
                ("all:2026-11-01:2026-11-30", True, "ready"),
                ("all:2026-12-01:2026-12-31", False, "ready"),
                ("group:10:2026-11-01:2026-11-30", True, "ready"),
                ("all:2027-01-01:2027-01-31", False, "failed"),
            ]
        ):
            snapshot_id = uuid4()
            session.add(
                ScheduleSnapshot(
                    id=snapshot_id,
                    scope=scope,
                    status=status,
                    started_at=published + timedelta(minutes=i),
                    completed_at=published + timedelta(minutes=i),
                )
            )
            session.flush()
            if active:
                session.add(ActiveScheduleSnapshot(scope=scope, snapshot_id=snapshot_id))
            session.commit()
        assert await repository.read_publication_time() == published
    engine.dispose()
