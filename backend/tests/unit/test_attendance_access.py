"""Проверки ресурсной авторизации посещаемости."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import ConnectError, Request
from starlette.requests import Request as ASGIRequest

from app.core.access_deps import get_access_client
from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app
from app.schemas.attendance import AttendanceBulkRequest
from app.schemas.journal import BulkResult
from app.services.attendance_service import AttendanceService


@pytest.mark.parametrize("roles", [("teacher",), ("methodist",), ("admin",)])
async def test_resource_permission_is_required_for_each_writing_role(roles):
    """Проверить ресурс, действие и автора до обращения к репозиторию."""
    actor = User(str(uuid4()), "test", roles)
    offering, key = uuid4(), uuid4()
    request = AttendanceBulkRequest(lesson_id=uuid4(), items=[])
    access = AsyncMock(spec=AccessClient)
    access.has_access.return_value = True
    repository = MagicMock(bulk_upsert=AsyncMock(return_value=BulkResult()))
    service = AttendanceService(repository, access)
    await service.bulk_upsert(offering, actor, key, request)
    access.has_access.assert_awaited_once_with(actor.id, "offering", str(offering), "write")
    access.has_access.return_value = False
    repository.bulk_upsert.reset_mock()
    with pytest.raises(ApiError) as error:
        await service.bulk_upsert(offering, actor, key, request)
    assert (error.value.status_code, error.value.code) == (403, "insufficient_scope")
    repository.bulk_upsert.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [
        NotImplementedError(),
        TimeoutError(),
        OSError(),
        ConnectError("test unavailable", request=Request("GET", "http://test")),
    ],
)
async def test_access_dependency_failure_prevents_writes(failure):
    """Вернуть контролируемый отказ при сбое проверки прав."""
    access = AsyncMock(spec=AccessClient)
    access.has_access.side_effect = failure
    repository = MagicMock(bulk_upsert=AsyncMock())
    with pytest.raises(ApiError) as error:
        await AttendanceService(repository, access).bulk_upsert(
            uuid4(),
            User(str(uuid4()), "test", ("teacher",)),
            uuid4(),
            AttendanceBulkRequest(lesson_id=uuid4(), items=[]),
        )
    assert (error.value.status_code, error.value.code) == (503, "access_unavailable")
    repository.bulk_upsert.assert_not_awaited()


@pytest.mark.parametrize("decision", [None, "true", 1, [], {}])
async def test_only_boolean_permission_grants_access(decision):
    """Отклонить повреждённое решение внешнего клиента."""
    access = AsyncMock(spec=AccessClient)
    access.has_access.return_value = decision
    repository = MagicMock(bulk_upsert=AsyncMock())
    with pytest.raises(ApiError) as error:
        await AttendanceService(repository, access).bulk_upsert(
            uuid4(),
            User(str(uuid4()), "test", ("teacher",)),
            uuid4(),
            AttendanceBulkRequest(lesson_id=uuid4(), items=[]),
        )
    assert error.value.status_code == 503
    repository.bulk_upsert.assert_not_awaited()


async def test_access_dependency_uses_shared_client_and_reports_missing_lifespan():
    """Получить клиент из общего состояния или вернуть 503."""
    request = ASGIRequest({"type": "http", "app": app})
    with pytest.raises(ApiError) as error:
        await get_access_client(request)
    assert error.value.code == "access_unavailable"
    app.state.access_client = AccessClient()
    assert await get_access_client(request) is app.state.access_client
