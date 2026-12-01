"""Проверки ключей, попаданий, промахов и отказов кэша расписания."""

from datetime import date
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.schedule_cache import SCHEDULE_CACHE_REVISION_KEY, ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key
from app.services.schedule_service import ScheduleService
from app.source.mock.schedule import GROUP_101_ID, MockScheduleSource


def query(**changes: Any) -> dict[str, Any]:
    """Собрать параметры одной разрешённой тестовой выборки."""
    values: dict[str, Any] = {
        "user_id": "user-1",
        "roles": ("methodist",),
        "access_scope": "dev:mock:all:v1",
        "date_from": date(2026, 11, 30),
        "date_to": date(2026, 12, 7),
        "group_id": GROUP_101_ID,
    }
    return values | changes


def setup_service() -> tuple[ScheduleService, Mock, Mock]:
    """Создать сервис с настоящей заглушкой источника и подставным Redis."""
    redis = Mock(spec=Redis)
    redis.get = AsyncMock(return_value=None)
    redis.get.side_effect = lambda key: b"0" if key == SCHEDULE_CACHE_REVISION_KEY else redis.get.return_value
    redis.eval = AsyncMock(return_value=1)
    source = Mock(spec=MockScheduleSource)
    source.fetch = AsyncMock(wraps=MockScheduleSource().fetch)
    return ScheduleService(source, ScheduleCache(redis)), redis, source


def test_key_is_stable_and_shared_across_users_in_same_access_scope() -> None:
    """Проверить общий ключ кэша для пользователей одной области видимости и отсутствие исходных значений."""
    first = build_schedule_cache_key(**query(user_id="user-1", roles=("teacher", "methodist", "teacher")))
    second = build_schedule_cache_key(**query(user_id="user-2", roles=("admin",)))
    assert first == second
    assert first.startswith("schedule:v1:")
    assert len(first.removeprefix("schedule:v1:")) == 64
    assert "user-1" not in first
    assert GROUP_101_ID not in first


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("access_scope", "another-group"),
        ("date_from", date(2026, 12, 1)),
        ("date_to", date(2026, 12, 8)),
        ("group_id", "another-group"),
        ("teacher_id", "teacher-2"),
        ("room_id", "room-2"),
        ("student_id", "student-2"),
        ("lesson_type", "lab"),
        ("include_cancelled", True),
        ("view", "by_day"),
        ("sort", "date,-pair_number"),
        ("limit", 1),
        ("cursor", "mock-001"),
    ],
)
def test_every_selection_parameter_changes_key(field: str, value: object) -> None:
    """Проверить разделение всех фильтров и контекста доступа."""
    assert build_schedule_cache_key(**query()) != build_schedule_cache_key(**query(**{field: value}))


async def test_miss_hit_and_expiry_refetch() -> None:
    """Проверить чтение источника один раз до истечения TTL и повторное заполнение."""
    service, redis, source = setup_service()
    first = await service.get_schedule(**query())
    assert first.items
    key = build_schedule_cache_key(**query())
    assert redis.eval.await_count == 1
    assert redis.eval.await_args.args[2] == key
    assert redis.eval.await_args.args[-1] == "60"
    redis.get.return_value = redis.eval.await_args.args[5].encode()
    for _ in range(9):
        assert await service.get_schedule(**query()) == first
    assert source.fetch.await_count == 1
    assert redis.eval.await_count == 1
    # После удаления ключа Redis возвращает None: TTL не обновляется при чтении.
    redis.get.return_value = None
    await service.get_schedule(**query())
    assert source.fetch.await_count == 2
    assert redis.eval.await_count == 2


async def test_empty_selection_is_cached() -> None:
    """Не считать пустой список занятий промахом кэша."""
    service, redis, source = setup_service()
    first = await service.get_schedule(**query(group_id="unknown"))
    assert first.items == []
    redis.get.return_value = redis.eval.await_args.args[5]
    assert await service.get_schedule(**query(group_id="unknown")) == first
    assert source.fetch.await_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        "invalid-json",
        "{}",
        "[]",
        '{"items":[{"id":1}],"meta":{},"_schedule_cache_revision":"0"}',
    ],
)
async def test_corrupt_cache_is_replaced(payload: str) -> None:
    """Перечитать источник и заменить непригодные данные кэша."""
    service, redis, source = setup_service()
    redis.get.return_value = payload
    result = await service.get_schedule(**query())
    assert result.items[0].id == "mock-001"
    assert source.fetch.await_count == 1
    assert redis.eval.await_count == 1


async def test_previous_revision_is_a_cache_miss() -> None:
    """Не выдавать старый ответ после смены поколения, даже если ключ ещё существует."""
    service, redis, source = setup_service()
    await service.get_schedule(**query())
    redis.get.return_value = redis.eval.await_args.args[5]
    redis.get.side_effect = lambda key: b"1" if key == SCHEDULE_CACHE_REVISION_KEY else redis.get.return_value
    await service.get_schedule(**query())
    assert source.fetch.await_count == 2


@pytest.mark.parametrize("value", [b"bad", b"\xff", 123])
async def test_corrupt_revision_bypasses_cache(value) -> None:
    """Перейти к источнику при повреждении служебной записи Redis."""
    service, redis, source = setup_service()
    redis.get.side_effect = None
    redis.get.return_value = value
    assert (await service.get_schedule(**query())).items
    assert source.fetch.await_count == 1
    redis.eval.assert_not_awaited()


@pytest.mark.parametrize("operation", ["get", "eval"])
async def test_redis_failure_does_not_hide_source_result(operation: str) -> None:
    """Вернуть расписание при ошибке чтения либо записи Redis."""
    service, redis, source = setup_service()
    getattr(redis, operation).side_effect = RedisConnectionError("Тестовый отказ")
    assert (await service.get_schedule(**query())).items
    assert source.fetch.await_count == 1


async def test_failed_source_is_not_cached() -> None:
    """Не сохранять ошибку источника как пустое успешное расписание."""
    service, redis, source = setup_service()
    source.fetch.side_effect = ConnectionError("Тестовый отказ")
    with pytest.raises(ConnectionError):
        await service.get_schedule(**query())
    redis.eval.assert_not_awaited()


async def test_pagination_keeps_separate_pages() -> None:
    """Передать фильтры и курсор в источник, сохранив страницы отдельно."""
    service, redis, source = setup_service()
    first = await service.get_schedule(**query(limit=1))
    second = await service.get_schedule(**query(limit=1, cursor=first.meta.next_cursor))
    assert [item.id for item in first.items] == ["mock-001"]
    assert [item.id for item in second.items] == ["mock-003"]
    assert redis.eval.await_args_list[0].args[2] != redis.eval.await_args_list[1].args[2]
    assert source.fetch.await_count == 2


async def test_invalidation_and_failure() -> None:
    """Удалить только указанный ключ и сообщить о невозможности удаления."""
    redis = Mock(spec=Redis)
    redis.delete = AsyncMock(return_value=1)
    cache = ScheduleCache(redis)
    key = build_schedule_cache_key(**query())
    assert await cache.invalidate(key)
    redis.delete.assert_awaited_once_with(key)
    redis.delete.side_effect = RedisConnectionError("Тестовый отказ")
    assert not await cache.invalidate(key)


@pytest.mark.parametrize("ttl", [0, 61])
def test_ttl_cannot_exceed_freshness_budget(ttl: int) -> None:
    """Отклонить TTL за пределами допустимой свежести расписания."""
    with pytest.raises(ValueError, match="TTL"):
        ScheduleService(MockScheduleSource(), ScheduleCache(AsyncMock(spec=Redis)), ttl)
