"""Проверки кэша решений и доверенных пользователей разработки."""

from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubPolicy


class ExpiringRedis:
    """Кэш с управляемыми часами для проверки границы TTL."""

    def __init__(self):
        self.now = 0
        self.values = {}

    async def get(self, key):
        value, deadline = self.values.get(key, (None, 0))
        return value if self.now < deadline else None

    async def set(self, key, value, *, ex):
        self.values[key] = (value, self.now + ex)


@pytest.mark.parametrize("decision", [True, False])
async def test_cached_decision_expires_after_sixty_seconds(decision):
    """Обновить и разрешение, и отказ на точной границе срока жизни."""
    provider = AsyncMock(has_access=AsyncMock(return_value=decision))
    redis = ExpiringRedis()
    client = AccessClient(provider, redis, namespace="dev:test")
    args = (str(uuid4()), "offering", str(uuid4()), "write")
    assert await client.has_access(*args) is decision
    redis.now = 59
    provider.has_access.return_value = not decision
    assert await client.has_access(*args) is decision
    assert provider.has_access.await_count == 1
    redis.now = 60
    assert await client.has_access(*args) is not decision
    assert provider.has_access.await_count == 2


async def test_every_authorization_dimension_and_policy_has_its_own_cache_key():
    """Разделить пользователей, ресурсы, действия, среду и версию политики."""
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    redis = ExpiringRedis()
    first = AccessClient(provider, redis, namespace="dev:one")
    for args in [
        ("alice", "offering", "101", "read"),
        ("bob", "offering", "101", "read"),
        ("alice", "group", "101", "read"),
        ("alice", "offering", "102", "read"),
        ("alice", "offering", "101", "write"),
    ]:
        await first.has_access(*args)
    await AccessClient(provider, redis, namespace="dev:two").has_access("alice", "offering", "101", "read")
    assert provider.has_access.await_count == len(redis.values) == 6
    assert all("alice" not in key and "bob" not in key for key in redis.values)


@pytest.mark.parametrize("decision", [None, 1, "true", {}, []])
async def test_malformed_decision_is_never_cached(decision):
    """Не принимать повреждённый ответ за разрешение или достоверный отказ."""
    redis = ExpiringRedis()
    client = AccessClient(AsyncMock(has_access=AsyncMock(return_value=decision)), redis)
    with pytest.raises(ApiError) as error:
        await client.has_access("u", "group", "1", "read")
    assert error.value.status_code == 503
    assert not redis.values


async def test_redis_failure_falls_back_to_provider_without_extending_permissions():
    """Проверить источник при недоступном Redis и вернуть его отказ."""
    redis = AsyncMock()
    redis.get.side_effect = RedisConnectionError()
    redis.set.side_effect = RedisConnectionError()
    provider = AsyncMock(has_access=AsyncMock(return_value=False))
    assert await AccessClient(provider, redis).has_access("u", "group", "1", "write") is False
    provider.has_access.assert_awaited_once()


async def test_unavailable_provider_does_not_cache_failure_or_read_old_decisions():
    """Не разрешать запрос при отсутствии провайдера и не кэшировать его ошибку."""
    redis = AsyncMock()
    with pytest.raises(ApiError):
        await AccessClient(redis=redis).has_access("u", "group", "1", "read")
    redis.get.assert_not_awaited()
    provider = AsyncMock(has_access=AsyncMock(side_effect=OSError()))
    with pytest.raises(ApiError):
        await AccessClient(provider, redis=None).has_access("u", "group", "1", "read")
    redis.set.assert_not_awaited()


def test_stub_uses_server_roles_and_rejects_unknown_tokens_and_non_dev(tmp_path):
    """Подтвердить только настроенный токен и запретить заглушку вне dev."""
    subject = uuid4()
    policy = StubPolicy.model_validate(
        {
            "principals": [{"id": str(subject), "login": "teacher", "roles": ["teacher"]}],
            "token_hashes": {sha256(b"local-test-token").hexdigest(): str(subject)},
        }
    )
    stub = StubAccessProvider(policy)
    assert stub.authenticate("local-test-token").roles == ("teacher",)
    with pytest.raises(ApiError) as error:
        stub.authenticate("forged-admin-token")
    assert error.value.status_code == 401
    path = tmp_path / "policy.json"
    path.write_text(policy.model_dump_json(), encoding="utf-8")
    for environment in ("stage", "prod"):
        with pytest.raises(ValueError):
            StubAccessProvider.from_file(str(path), environment=environment)
