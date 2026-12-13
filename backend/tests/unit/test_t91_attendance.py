"""Проверки схем, частичных ошибок и контракта посещаемости Т9.1."""

from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.core.deps import User
from app.core.errors import ApiError
from app.main import app
from app.schemas.attendance import AttendanceBulkItem, AttendanceBulkRequest
from app.schemas.journal import BulkResult
from app.services.attendance_service import AttendanceService
from scripts.export_openapi import verify_openapi_contract


def test_default_and_limit() -> None:
    """Применить absent только к переданной записи и ограничить размер пакета."""
    assert AttendanceBulkItem(student_id=uuid4()).status == "absent"
    for status in ("present", "absent", "late", "excused", "sick"):
        assert AttendanceBulkItem(student_id=uuid4(), status=status).status == status
    lesson = uuid4()
    AttendanceBulkRequest(lesson_id=lesson, items=[{}] * 200)
    with pytest.raises(ValidationError):
        AttendanceBulkRequest(lesson_id=lesson, items=[{}] * 201)


async def test_partial_validation_and_stable_fingerprint() -> None:
    """Передать только допустимые записи, сохранив индексы ошибок."""
    repository = MagicMock()
    repository.bulk_upsert = AsyncMock(return_value=BulkResult())
    service = AttendanceService(repository, AsyncMock(has_access=AsyncMock(return_value=True)))
    user = User(id=str(uuid4()), login="teacher", roles=("teacher",))
    offering, key, student = uuid4(), uuid4(), uuid4()
    request = AttendanceBulkRequest(
        lesson_id=uuid4(),
        items=[
            {"student_id": str(student)},
            {"student_id": str(uuid4()), "status": "unknown"},
            {"student_id": "invalid", "status": "present"},
            None,
            "present",
        ],
    )
    await service.bulk_upsert(offering, user, key, request)
    args = repository.bulk_upsert.await_args.args
    assert args[:5] == (offering, request.lesson_id, UUID(user.id), user.roles, key)
    assert args[6][0][1].status == "absent"
    assert [error.index for error in args[7]] == [1, 2, 3, 4]
    await service.bulk_upsert(offering, user, key, request)
    assert repository.bulk_upsert.await_args.args[5] == args[5]


@pytest.mark.parametrize(
    "roles,user_id,status",
    [
        (("student",), str(uuid4()), 403),
        (("parent",), str(uuid4()), 403),
        (("curator",), str(uuid4()), 403),
        (("methodist",), "dev", 503),
    ],
)
async def test_reject_untrusted_actor(roles, user_id, status) -> None:
    """Не обращаться к БД без разрешённой роли и подтверждённого UUID автора."""
    repository = MagicMock()
    repository.bulk_upsert = AsyncMock()
    with pytest.raises(ApiError) as error:
        await AttendanceService(repository, AsyncMock(has_access=AsyncMock(return_value=True))).bulk_upsert(
            uuid4(), User(user_id, "test", roles), uuid4(), AttendanceBulkRequest(lesson_id=uuid4(), items=[])
        )
    assert error.value.status_code == status
    repository.bulk_upsert.assert_not_awaited()


def test_attendance_contract_matches_both_reference_specs() -> None:
    """Проверить поля, статусы, ключ и соответствие обеим эталонным спецификациям."""
    schema = app.openapi()
    operation = schema["paths"]["/api/v1/journal/offerings/{offering_id}/attendance:bulk"]["post"]
    assert operation["operationId"] == "bulkUpsertAttendance"
    assert operation["security"] == [{"bearerAuth": []}]
    assert next(p for p in operation["parameters"] if p["name"] == "Idempotency-Key")["required"]
    assert schema["components"]["schemas"]["AttendanceBulkRequest"]["properties"]["items"]["maxItems"] == 200
    verify_openapi_contract(schema)


async def test_api_requires_authentication_and_valid_request(client):
    """Сохранить 401 без Bearer и не принимать повреждённые корневые поля."""
    from app.core.deps import get_current_user
    from app.core.journal_deps import get_attendance_service

    path = f"/api/v1/journal/offerings/{uuid4()}/attendance:bulk"
    body = {"lesson_id": str(uuid4()), "items": []}
    assert (await client.post(path, json=body, headers={"Idempotency-Key": str(uuid4())})).status_code == 401
    app.dependency_overrides[get_current_user] = lambda: User(str(uuid4()), "test", ("methodist",))
    app.dependency_overrides[get_attendance_service] = lambda: MagicMock()
    try:
        for data, headers in [
            (body, {"Idempotency-Key": "invalid"}),
            ({"lesson_id": "invalid", "items": []}, {"Idempotency-Key": str(uuid4())}),
            ({"lesson_id": str(uuid4()), "items": {}}, {"Idempotency-Key": str(uuid4())}),
        ]:
            response = await client.post(path, json=data, headers=headers)
            assert response.status_code == 400
            assert response.headers["content-type"] == "application/problem+json"
            assert response.json()["trace_id"]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_attendance_service, None)


@pytest.mark.parametrize("reason", [None, "Основание", "  Основание  ", ""])
def test_optional_reason_is_normalized_without_new_minimum(reason):
    request = AttendanceBulkRequest(lesson_id=uuid4(), items=[], reason=reason)
    assert request.reason == (reason.strip() if reason is not None else None)
    with pytest.raises(ValidationError):
        AttendanceBulkRequest(lesson_id=uuid4(), items=[], reason="ошибка\x00")


@pytest.mark.parametrize("explicit_null", [False, True])
async def test_absent_reason_keeps_legacy_fingerprint(explicit_null):
    import json
    from hashlib import sha256

    repository = MagicMock()
    repository.bulk_upsert = AsyncMock(return_value=BulkResult())
    access = AsyncMock(has_access=AsyncMock(return_value=True))
    user = User(str(uuid4()), "test", ("teacher",))
    body = {"lesson_id": str(uuid4()), "items": [{"student_id": str(uuid4())}]}
    legacy_hash = sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    request = AttendanceBulkRequest.model_validate(body | ({"reason": None} if explicit_null else {}))
    await AttendanceService(repository, access).bulk_upsert(uuid4(), user, uuid4(), request)
    assert repository.bulk_upsert.await_args.args[5] == legacy_hash


@pytest.mark.parametrize(
    "age,roles,reason,expected",
    [
        (30, ("teacher",), None, None),
        (31, ("teacher",), "Основание", 403),
        (31, ("methodist",), None, 422),
        (31, ("admin",), "  ", 422),
        (31, ("methodist",), "а", None),
        (31, ("admin",), "а", None),
    ],
)
def test_attendance_calendar_window(age, roles, reason, expected, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.core.attendance_rules import require_attendance_edit_window
    from app.core.config import settings

    monkeypatch.setattr(settings, "journal_utc_offset_minutes", 180)
    now = datetime(2026, 12, 13, 8, tzinfo=UTC)
    lesson = now.date() - timedelta(days=age)
    if expected is None:
        require_attendance_edit_window(lesson, now, roles, reason)
    else:
        with pytest.raises(ApiError) as error:
            require_attendance_edit_window(lesson, now, roles, reason)
        assert error.value.status_code == expected


def test_local_midnight_changes_window_for_both_writers(monkeypatch):
    from datetime import UTC, date, datetime

    from app.core.attendance_rules import require_attendance_edit_window
    from app.core.config import settings

    monkeypatch.setattr(settings, "journal_utc_offset_minutes", 180)
    lesson = date(2026, 11, 13)
    require_attendance_edit_window(lesson, datetime(2026, 12, 13, 20, 59, tzinfo=UTC), ("teacher",), None)
    with pytest.raises(ApiError) as error:
        require_attendance_edit_window(lesson, datetime(2026, 12, 13, 21, 1, tzinfo=UTC), ("teacher",), None)
    assert error.value.code == "edit_window_expired"
