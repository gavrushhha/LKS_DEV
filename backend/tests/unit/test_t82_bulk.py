"""Проверки массового запроса оценок и закрытого доступа к записи."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.api.v1.journal import require_grade_write_access
from app.core.errors import ApiError
from app.core.journal_deps import get_journal_service
from app.main import app
from app.models.grading_scale import GradingScale
from app.models.journal import BulkRequestRecord, Grade, Offering
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import BulkResult, GradeBulkItem, GradeBulkRequest
from app.services.journal_service import JournalService


async def test_bulk_validation_is_partial_and_hash_is_stable() -> None:
    """Оставить корректные записи и вернуть позиции некорректных."""
    repository = MagicMock()
    repository.bulk_create_grades = AsyncMock(return_value=BulkResult())
    service = JournalService(repository)
    student = uuid4()
    offering, actor, key = uuid4(), uuid4(), uuid4()
    request = GradeBulkRequest(
        items=[
            {"student_id": str(student), "value": "5", "grade_type": "current", "weight": "1.25"},
            {"student_id": "invalid", "value": "4", "grade_type": "current"},
            {"student_id": str(student), "value": "5", "grade_type": "current", "weight": "2.345"},
        ]
    )
    await service.bulk_create_grades(offering, actor, key, request)
    args = repository.bulk_create_grades.await_args.args
    assert args[4][0][0] == 0
    assert args[4][0][1].weight == Decimal("1.25")
    assert [error.index for error in args[5]] == [1, 2]
    fingerprint = args[3]
    await service.bulk_create_grades(offering, actor, key, request)
    assert repository.bulk_create_grades.await_args.args[3] == fingerprint


async def test_bulk_denied_without_rights(client: AsyncClient) -> None:
    """Без проверки прав и состава группы не выполнять запись."""
    response = await client.post(
        f"/api/v1/journal/offerings/{uuid4()}/grades:bulk",
        json={"items": []},
        headers={"Authorization": "Bearer test", "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 503
    assert response.json()["code"] == "access_unavailable"


async def test_bulk_forwards_key_and_response(client: AsyncClient) -> None:
    """Передать ключ идемпотентности и записи в сервис при тестовом доступе."""
    actor, offering, key = uuid4(), uuid4(), uuid4()
    service = MagicMock()
    service.bulk_create_grades = AsyncMock(return_value=BulkResult(applied=1, created=1))

    async def allow():
        return actor

    app.dependency_overrides[require_grade_write_access] = allow
    app.dependency_overrides[get_journal_service] = lambda: service
    try:
        response = await client.post(
            f"/api/v1/journal/offerings/{offering}/grades:bulk",
            json={"items": [{"student_id": str(uuid4()), "value": "5", "grade_type": "current"}]},
            headers={"Idempotency-Key": str(key)},
        )
        assert response.status_code == 200
        assert response.json()["created"] == 1
        assert service.bulk_create_grades.await_args.args[:3] == (offering, actor, key)
    finally:
        app.dependency_overrides.pop(require_grade_write_access, None)
        app.dependency_overrides.pop(get_journal_service, None)


def test_bulk_openapi_describes_item_fields() -> None:
    """Публиковать поля строки, сохраняя частичную валидацию при выполнении."""
    schema = app.openapi()
    bulk = schema["components"]["schemas"]["GradeBulkRequest"]
    item = bulk["properties"]["items"]["items"]
    if "$ref" in item:
        item = schema["components"]["schemas"][item["$ref"].rsplit("/", 1)[-1]]
    assert {"student_id", "value", "grade_type"}.issubset(item["properties"])
    assert bulk["properties"]["items"]["maxItems"] == 500


async def test_bulk_rejects_closed_statement() -> None:
    """Не записывать оценки, если последняя ведомость закрыта."""
    offering_id, actor, key = uuid4(), uuid4(), uuid4()
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering_id, request_hash="hash"),
            Offering(
                id=offering_id, period_id=uuid4(), teacher_id=actor, curriculum_unit_id=uuid4(), group_id="1"
            ),
            "closed",
        ]
    )
    with pytest.raises(ApiError) as error:
        await JournalRepository(session).bulk_create_grades(offering_id, actor, key, "hash", [], [])
    assert error.value.code == "statement_closed"
    assert error.value.status_code == 403
    session.add_all.assert_not_called()


async def test_bulk_validates_scale_and_skips_identical_grade() -> None:
    """Отклонить значение вне шкалы и пропустить уже сохранённое без изменений."""
    offering_id, actor, key, scale_id, student = (uuid4() for _ in range(5))
    existing = Grade(value="5", weight=Decimal("1.0"), comment=None)
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering_id, request_hash="hash"),
            Offering(
                id=offering_id,
                period_id=uuid4(),
                teacher_id=actor,
                curriculum_unit_id=uuid4(),
                group_id="1",
                grading_scale_id=scale_id,
            ),
            None,
            existing,
        ]
    )
    session.get = AsyncMock(return_value=GradingScale(id=scale_id, name="Тест", values=["2", "3", "4", "5"]))
    session.flush = AsyncMock()
    valid = GradeBulkItem(student_id=student, value="5", grade_type="current")
    invalid = GradeBulkItem(student_id=student, value="9", grade_type="exam")
    result = await JournalRepository(session).bulk_create_grades(
        offering_id, actor, key, "hash", [(0, valid), (1, invalid)], []
    )
    assert result.skipped == 1
    assert [(error.index, error.code) for error in result.errors] == [(1, "invalid_grade_value")]
    session.add_all.assert_not_called()


async def test_bulk_accepts_500_and_rejects_501() -> None:
    """Проверить предельное число записей до обращения к базе."""
    from pydantic import ValidationError

    item = {"student_id": str(uuid4()), "value": "5", "grade_type": "current"}
    repository = MagicMock()
    repository.bulk_create_grades = AsyncMock(return_value=BulkResult())
    service = JournalService(repository)
    request = GradeBulkRequest.model_validate({"items": [item] * 500})
    await service.bulk_create_grades(uuid4(), uuid4(), uuid4(), request)
    assert len(repository.bulk_create_grades.await_args.args[4]) == 500
    with pytest.raises(ValidationError):
        GradeBulkRequest.model_validate({"items": [item] * 501})
