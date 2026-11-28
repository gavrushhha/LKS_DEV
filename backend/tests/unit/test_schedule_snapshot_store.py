"""Тесты хранения резервных копий расписания в Redis."""

from unittest.mock import AsyncMock, call

import pytest

from app.core.config import Settings, settings
from app.core.schedule_snapshot_store import RedisScheduleSnapshotStore
from app.schemas.schedule import ScheduleList


async def test_snapshot_key_and_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запись задаёт срок жизни снимка, а чтение сохраняет исходный срок."""
    default_ttl = Settings.model_fields["schedule_snapshot_ttl_seconds"].default
    assert default_ttl == 172800
    monkeypatch.setattr(settings, "schedule_snapshot_ttl_seconds", default_ttl)

    redis = AsyncMock()
    store = RedisScheduleSnapshotStore(redis)
    cache_key = "schedule:v1:test-group-101"
    snapshot_key = "snapshot:schedule:v1:test-group-101"
    schedule = ScheduleList(items=[])
    payload = schedule.model_dump_json()

    await store.save(cache_key, schedule)
    redis.set.assert_awaited_once_with(snapshot_key, payload, ex=172800)

    redis.reset_mock()
    redis.get.return_value = payload
    assert await store.load(cache_key) == schedule
    assert redis.mock_calls == [call.get(snapshot_key)]


@pytest.mark.parametrize("payload", ["{}", '{"unrelated":"payload"}', '{"items":null}', "broken"])
async def test_invalid_snapshot_is_unavailable(payload: str) -> None:
    """Повреждённые данные в Redis нельзя показывать как расписание без занятий."""
    redis = AsyncMock()
    redis.get.return_value = payload
    assert await RedisScheduleSnapshotStore(redis).load("schedule:v1:101") is None
