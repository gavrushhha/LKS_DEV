"""Проверки правил заявок без внешних систем."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.student_requests import RequestStatus
from app.integrations.access import AccessClient
from app.integrations.request_edo import prepare_stub
from app.services.student_requests import StudentRequestService, validate_answers


def test_template_validation_rejects_unknown_and_bad_types() -> None:
    template = {"fields": [{"name": "count", "type": "integer", "required": True}]}
    validate_answers(template, {"count": 1})
    for answers in ({}, {"count": True}, {"count": 1, "extra": "x"}):
        with pytest.raises(ApiError) as error:
            validate_answers(template, answers)
        assert error.value.status_code == 422


def test_study_certificate_requires_paper_location() -> None:
    template = {
        "kind": "study_certificate",
        "fields": [
            {"name": "delivery", "type": "string", "required": True},
            {"name": "pickup_location", "type": "string"},
        ],
    }
    validate_answers(template, {"delivery": "electronic"})
    with pytest.raises(ApiError):
        validate_answers(template, {"delivery": "paper", "pickup_location": " "})
    validate_answers(template, {"delivery": "paper", "pickup_location": "Учебный офис"})


async def test_other_student_cannot_read_request() -> None:
    owner, stranger, request_id = uuid4(), uuid4(), uuid4()
    item = MagicMock(id=request_id, student_id=owner, status=RequestStatus.ACCEPTED)
    repo = MagicMock()
    repo.request = AsyncMock(return_value=item)
    access = MagicMock(has_access=AsyncMock(return_value=True))
    service = StudentRequestService(repo, access)
    with pytest.raises(ApiError) as error:
        await service.get(User(id=str(stranger), login="test", roles=("student",)), request_id)
    assert error.value.status_code == 403
    access.has_access.assert_not_awaited()


async def test_owner_uuid_comparison_is_not_case_sensitive() -> None:
    owner, request_id = uuid4(), uuid4()
    item = MagicMock(id=request_id, student_id=owner, status=RequestStatus.ACCEPTED)
    repo = MagicMock(request=AsyncMock(return_value=item))
    access = MagicMock(has_access=AsyncMock(return_value=True))
    result = await StudentRequestService(repo, access).get(
        User(id=str(owner).upper(), login="student", roles=("student",)), request_id
    )
    assert result is item


async def test_create_checks_template_access_before_lookup() -> None:
    user = User(id=str(uuid4()), login="student", roles=("student",))
    repo = MagicMock(template=AsyncMock())
    access = MagicMock(has_access=AsyncMock(return_value=False))
    with pytest.raises(ApiError) as error:
        await StudentRequestService(repo, access).create(user, uuid4(), {})
    assert error.value.status_code == 403
    repo.template.assert_not_awaited()


async def test_teacher_cannot_read_request_even_if_provider_allows() -> None:
    item = MagicMock(id=uuid4(), student_id=uuid4(), status=RequestStatus.ACCEPTED)
    repo = MagicMock(request=AsyncMock(return_value=item))
    access = MagicMock(has_access=AsyncMock(return_value=True))
    with pytest.raises(ApiError) as error:
        await StudentRequestService(repo, access).get(
            User(id=str(uuid4()), login="test", roles=("teacher",)), item.id
        )
    assert error.value.status_code == 403


async def test_staff_cannot_read_request_outside_authorized_scope() -> None:
    item = MagicMock(id=uuid4(), student_id=uuid4(), scope_id="group-a", status=RequestStatus.ACCEPTED)
    repo = MagicMock(request=AsyncMock(return_value=item))
    access = MagicMock(has_access=AsyncMock(return_value=False))
    user = User(id=str(uuid4()), login="staff", roles=("methodist",))
    with pytest.raises(ApiError) as error:
        await StudentRequestService(repo, access).get(user, item.id)
    assert error.value.status_code == 403
    access.has_access.assert_awaited_once_with(user.id, "student_request", "group-a", "read", fresh=False)


async def test_cached_permission_remains_until_expiry_after_revocation() -> None:
    """Зафиксировать существующий TTL без утверждения о мгновенном отзыве."""
    owner, request_id = uuid4(), uuid4()
    item = MagicMock(id=request_id, student_id=owner, status=RequestStatus.ACCEPTED)
    repo = MagicMock(request=AsyncMock(return_value=item))
    provider = MagicMock(has_access=AsyncMock(side_effect=[True, False]))
    cache = MagicMock(get=AsyncMock(side_effect=[None, "true", None]), set=AsyncMock())
    service = StudentRequestService(repo, AccessClient(provider, cache, namespace="synthetic"))
    user = User(id=str(owner), login="student", roles=("student",))
    assert await service.get(user, request_id) is item
    assert await service.get(user, request_id) is item
    with pytest.raises(ApiError) as error:
        await service.get(user, request_id)
    assert error.value.status_code == 403
    assert provider.has_access.await_count == 2
    assert cache.set.await_args_list[0].kwargs["ex"] == 60


def test_edo_stub_never_claims_sent() -> None:
    request_id = uuid4()
    with pytest.raises(ApiError) as error:
        prepare_stub(request_id, enabled=False)
    assert error.value.status_code == 503
    assert prepare_stub(request_id, enabled=True)["status"] == "stub_not_sent"
