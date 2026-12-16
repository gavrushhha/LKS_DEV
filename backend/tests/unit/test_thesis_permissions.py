"""Проверки назначений для рецензирования и допуска."""

from hashlib import sha256
from uuid import uuid4

import pytest

from app.integrations.access_stub import StubAccessProvider, StubPolicy


@pytest.mark.asyncio
async def test_review_and_admission_grants_are_scoped():
    """Разрешить действия только на конкретной работе назначенному участнику."""
    reviewer, other, work, foreign_work = uuid4(), uuid4(), uuid4(), uuid4()
    policy = StubPolicy.model_validate(
        {
            "principals": [
                {"id": str(reviewer), "login": "reviewer", "roles": ["reviewer"]},
                {"id": str(other), "login": "other", "roles": ["reviewer"]},
            ],
            "token_hashes": {},
            "grants": [
                {
                    "user_id": str(reviewer),
                    "resource": "thesis_work",
                    "resource_id": str(work),
                    "actions": ["thesis_review"],
                }
            ],
        }
    )
    provider = StubAccessProvider(policy)
    assert await provider.has_access(str(reviewer), "thesis_work", str(work), "thesis_review")
    assert not await provider.has_access(str(reviewer), "thesis_work", str(foreign_work), "thesis_review")
    assert not await provider.has_access(str(other), "thesis_work", str(work), "thesis_review")
    assert not await provider.has_access(str(reviewer), "thesis_work", str(work), "thesis_admit")


@pytest.mark.parametrize("roles", [("student",), ("reviewer",), ("teacher",), ("student", "admin")])
async def test_wildcards_do_not_confirm_ownership_or_assignment(roles):
    """Не подменять владение и назначение общим разрешением даже при нескольких ролях."""
    actor, student, work = uuid4(), uuid4(), uuid4()
    grants = [
        ("student", "*", ["thesis_create"]),
        ("student", str(student), ["thesis_create"]),
        ("thesis_work", "*", ["read", "thesis_review", "thesis_admit"]),
        ("thesis_work", str(work), ["read", "thesis_review"]),
    ]
    policy = StubPolicy.model_validate(
        {
            "principals": [{"id": actor, "login": "test", "roles": roles}],
            "token_hashes": {},
            "grants": [
                {"user_id": actor, "resource": resource, "resource_id": key, "actions": actions}
                for resource, key, actions in grants
            ],
        }
    )
    provider = StubAccessProvider(policy)
    user = str(actor)
    assert await provider.has_access(user, "student", str(student), "thesis_create")
    assert await provider.has_access(user, "thesis_work", str(work), "read")
    assert await provider.has_access(user, "thesis_work", str(work), "thesis_review")
    for key in (user, str(uuid4())):
        assert not await provider.has_access(user, "student", key, "thesis_create")
        assert await provider.has_access(user, "thesis_work", key, "read") == ("admin" in roles)
        assert not await provider.has_access(user, "thesis_work", key, "thesis_review")
        assert not await provider.has_access(user, "thesis_work", key, "thesis_admit")
    assert provider.namespace != sha256(policy.model_dump_json().encode()).hexdigest()
