"""Проверки назначений для рецензирования и допуска."""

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
