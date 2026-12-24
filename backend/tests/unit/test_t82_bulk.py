"""Проверки массового запроса оценок и закрытого доступа к записи."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.api.v1.journal import require_grade_write_access
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.journal_deps import get_journal_service
from app.domain.rules import is_grade_lower
from app.main import app
from app.models.grading_scale import GradingScale
from app.models.journal import BulkRequestRecord, Grade, Lesson, Offering
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import BulkResult, GradeBulkItem, GradeBulkRequest
from app.services.journal_service import JournalService

pytestmark = pytest.mark.usefixtures("trusted_resource_access", "isolated_gradebook_updates")


async def test_bulk_validation_is_partial_and_hash_is_stable() -> None:
    """Оставить корректные записи и вернуть позиции некорректных."""
    repository = MagicMock()
    repository.bulk_create_grades = AsyncMock(return_value=BulkResult())
    service = JournalService(repository)
    student = uuid4()
    offering, actor, key = uuid4(), uuid4(), uuid4()
    request = GradeBulkRequest(
        items=[
            {"student_id": str(student), "value": "5", "grade_type": "current", "weight": 1.25},
            {"student_id": "invalid", "value": "4", "grade_type": "current"},
            {"student_id": str(student), "value": "5", "grade_type": "current", "weight": 2.345},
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
    app.dependency_overrides[get_current_user] = lambda: User(str(uuid4()), "test", ("student",))
    try:
        response = await client.post(
            f"/api/v1/journal/offerings/{uuid4()}/grades:bulk",
            json={"items": []},
            headers={"Authorization": "Bearer test", "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 403
        assert response.json()["code"] == "insufficient_scope"
    finally:
        app.dependency_overrides.pop(get_current_user)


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
            headers={"Idempotency-Key": str(key), "Authorization": "Bearer test"},
        )
        assert response.status_code == 200
        assert response.json()["created"] == 1
        assert service.bulk_create_grades.await_args.args[:3] == (offering, actor, key)
        assert service.bulk_create_grades.await_args.kwargs["actor_roles"] == ("methodist",)
    finally:
        app.dependency_overrides.pop(require_grade_write_access, None)
        app.dependency_overrides.pop(get_journal_service, None)


def test_bulk_openapi_describes_item_fields() -> None:
    """Публиковать поля строки, сохраняя частичную валидацию при выполнении."""
    schema = app.openapi()
    path = "/api/v1/journal/offerings/{offering_id}/grades:bulk"
    header = next(p for p in schema["paths"][path]["post"]["parameters"] if p["name"] == "Idempotency-Key")
    assert header["required"] is False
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
            Offering(
                id=offering_id, period_id=uuid4(), teacher_id=actor, curriculum_unit_id=uuid4(), group_id="1"
            ),
            True,
            "closed",
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering_id, request_hash="hash"),
        ]
    )
    with pytest.raises(ApiError) as error:
        await JournalRepository(session).bulk_create_grades(
            offering_id, actor, key, "hash", [], [], actor_roles=("teacher",)
        )
    assert error.value.code == "statement_closed"
    assert error.value.status_code == 403
    session.add_all.assert_not_called()


async def test_bulk_validates_scale_and_skips_identical_grade() -> None:
    """Отклонить значение вне шкалы и пропустить уже сохранённое без изменений."""
    offering_id, actor, key, scale_id, student = (uuid4() for _ in range(5))
    existing = Grade(student_id=student, grade_type="current", value="5", weight=Decimal("1.0"), comment=None)
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            Offering(
                id=offering_id,
                period_id=uuid4(),
                teacher_id=actor,
                curriculum_unit_id=uuid4(),
                group_id="1",
                grading_scale_id=scale_id,
            ),
            True,
            None,
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering_id, request_hash="hash"),
        ]
    )
    session.get = AsyncMock(return_value=GradingScale(id=scale_id, name="Тест", values=["2", "3", "4", "5"]))
    session.flush = AsyncMock()
    session.scalars = AsyncMock(side_effect=[[student], [existing]])
    valid = GradeBulkItem(student_id=student, value="5", grade_type="current")
    invalid = GradeBulkItem(student_id=student, value="9", grade_type="exam")
    result = await JournalRepository(session).bulk_create_grades(
        offering_id, actor, key, "hash", [(0, valid), (1, invalid)], [], actor_roles=("teacher",)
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


@pytest.mark.parametrize(
    ("old", "new", "values", "passing", "lower"),
    [
        ("10", "9", ["9", "10"], None, True),
        ("9", "10", ["9", "10"], None, False),
        ("Зачтено", "Не зачтено", ["Не зачтено", "Зачтено"], "Зачтено", True),
        ("Не зачтено", "Зачтено", ["Не зачтено", "Зачтено"], "Зачтено", False),
    ],
)
def test_grade_order_is_not_lexicographic(old, new, values, passing, lower) -> None:
    """Сопоставить оценки по числу или смыслу зачётной шкалы."""
    assert is_grade_lower(old, new, values, passing) is lower


def test_grade_order_unknown_fails_closed() -> None:
    """Не угадывать порядок произвольных текстовых значений."""
    with pytest.raises(ValueError):
        is_grade_lower("A", "B", ["A", "B", "C"], None)


@pytest.mark.parametrize(
    ("hours", "value", "comment", "updated"),
    [
        (1, "4", None, False),
        (1, "4", "Причина изменения", True),
        (25, "5", None, False),
        (25, "5", "Причина изменения", True),
    ],
)
async def test_bulk_update_requires_comment_when_needed(
    hours, value, comment, updated, isolated_gradebook_updates: AsyncMock
) -> None:
    """Проверить изменение, комментарий и запись аудита для каждой оценки."""
    offering, actor, key, scale_id, student = (uuid4() for _ in range(5))
    grade = Grade(
        student_id=student,
        grade_type="current",
        id=uuid4(),
        value="5",
        weight=Decimal("1.0"),
        comment=None,
        created_at=datetime.now(UTC) - timedelta(hours=hours),
        updated_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            Offering(
                id=offering,
                period_id=uuid4(),
                teacher_id=actor,
                curriculum_unit_id=uuid4(),
                group_id="1",
                grading_scale_id=scale_id,
            ),
            True,
            None,
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering, request_hash="hash"),
        ]
    )
    session.get = AsyncMock(return_value=GradingScale(id=scale_id, name="Тест", values=["4", "5"]))
    session.flush = AsyncMock()
    session.scalars = AsyncMock(side_effect=[[student], [grade]])
    item = GradeBulkItem(
        student_id=student,
        value=value,
        grade_type="current",
        weight=Decimal("2"),
        **({"comment": comment} if comment is not None else {}),
    )
    result = await JournalRepository(session).bulk_create_grades(
        offering, actor, key, "hash", [(0, item)], [], actor_roles=("teacher",)
    )
    isolated_gradebook_updates.assert_awaited_once_with(
        session, {student} if updated else set(), "journal_grade"
    )
    if updated:
        assert result.updated == 1 and result.applied == 1
        assert grade.value == value
        assert session.add.call_args.args[0].action == "updated"
    else:
        assert result.updated == 0
        assert result.errors[0].code == "comment_required"
        session.add.assert_not_called()


async def test_bulk_update_old_lesson_keeps_audit() -> None:
    """Разрешить давнюю правку преподавателя с аудитом прежнего и нового значения."""
    offering, actor, key, scale_id, student, lesson_id = (uuid4() for _ in range(6))
    grade = Grade(
        student_id=student,
        grade_type="current",
        id=uuid4(),
        value="5",
        weight=Decimal("1"),
        comment=None,
        created_at=datetime.now(UTC) - timedelta(days=31),
        updated_at=datetime.now(UTC) - timedelta(days=31),
    )
    lesson = Lesson(id=lesson_id, offering_id=offering, date=(datetime.now(UTC) - timedelta(days=31)).date())
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            Offering(
                id=offering,
                period_id=uuid4(),
                teacher_id=actor,
                curriculum_unit_id=uuid4(),
                group_id="1",
                grading_scale_id=scale_id,
            ),
            True,
            None,
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering, request_hash="hash"),
            None,
        ]
    )
    session.get = AsyncMock(side_effect=[GradingScale(id=scale_id, name="Тест", values=["4", "5"]), lesson])
    session.flush = AsyncMock()
    grade.lesson_id = lesson_id
    session.scalars = AsyncMock(side_effect=[[student], [lesson], [grade]])
    item = GradeBulkItem(
        student_id=student, lesson_id=lesson_id, value="4", grade_type="current", comment="Причина изменения"
    )
    result = await JournalRepository(session).bulk_create_grades(
        offering, actor, key, "hash", [(0, item)], [], actor_roles=("teacher",)
    )
    assert not result.errors and result.updated == 1
    assert session.add.call_args.args[0].actor_id == actor


async def test_bulk_weight_boundaries_preserve_partial_success() -> None:
    """Принимать 99.99 и вернуть ошибки только для недопустимых весов."""
    repository = MagicMock()
    repository.bulk_create_grades = AsyncMock(return_value=BulkResult())
    service = JournalService(repository)
    base = {"student_id": str(uuid4()), "value": "5", "grade_type": "current"}
    request = GradeBulkRequest.model_validate(
        {
            "items": [
                base | {"weight": 99.99},
                base | {"weight": 100.0},
                base | {"weight": 1.234},
                base | {"weight": -0.01},
            ]
        }
    )
    await service.bulk_create_grades(uuid4(), uuid4(), uuid4(), request)
    args = repository.bulk_create_grades.await_args.args
    assert [(index, item.weight) for index, item in args[4]] == [(0, Decimal("99.99"))]
    assert [error.index for error in args[5]] == [1, 2, 3]


@pytest.mark.parametrize(
    ("roles", "comment", "allowed", "error_code"),
    [
        (("methodist",), "Причина изменения", True, None),
        (("methodist",), "коротко", False, "comment_required"),
        (("teacher",), "Причина изменения", True, None),
    ],
)
async def test_bulk_old_grade_keeps_comment_rule(roles, comment, allowed, error_code) -> None:
    """Сохранить требование комментария независимо от роли и давности занятия."""
    offering, actor, key, scale_id, student, lesson_id = (uuid4() for _ in range(6))
    grade = Grade(
        student_id=student,
        grade_type="current",
        id=uuid4(),
        value="5",
        weight=Decimal("1"),
        comment=None,
        created_at=datetime.now(UTC) - timedelta(days=31),
        updated_at=datetime.now(UTC),
    )
    lesson = Lesson(id=lesson_id, offering_id=offering, date=(datetime.now(UTC) - timedelta(days=31)).date())
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            Offering(
                id=offering,
                period_id=uuid4(),
                teacher_id=actor,
                curriculum_unit_id=uuid4(),
                group_id="1",
                grading_scale_id=scale_id,
            ),
            *([True] if "teacher" in roles else []),
            None,
            key,
            BulkRequestRecord(key=key, actor_id=actor, offering_id=offering, request_hash="hash"),
            None,
        ]
    )
    session.get = AsyncMock(side_effect=[GradingScale(id=scale_id, name="Тест", values=["4", "5"]), lesson])
    session.flush = AsyncMock()
    grade.lesson_id = lesson_id
    session.scalars = AsyncMock(side_effect=[[student], [lesson], [grade]])
    item = GradeBulkItem(
        student_id=student, lesson_id=lesson_id, value="4", grade_type="current", comment=comment
    )
    result = await JournalRepository(session).bulk_create_grades(
        offering, actor, key, "hash", [(0, item)], [], actor_roles=roles
    )
    if allowed:
        assert result.updated == 1
        assert session.add.call_args.args[0].actor_id == actor
    else:
        assert result.errors[0].code == error_code
        session.add.assert_not_called()


async def test_bulk_rejects_only_rows_with_unstorable_text():
    """Ошибки Unicode и PostgreSQL TEXT относятся к отдельной строке."""
    repository = MagicMock()
    repository.bulk_create_grades = AsyncMock(return_value=BulkResult())
    valid = {"student_id": str(uuid4()), "value": "5", "grade_type": "current"}
    request = GradeBulkRequest(
        items=[valid | {"comment": "bad\x00text"}, valid | {"comment": "\ud800"}, valid]
    )
    await JournalService(repository).bulk_create_grades(uuid4(), uuid4(), uuid4(), request)
    args = repository.bulk_create_grades.await_args.args
    assert [index for index, _ in args[4]] == [2]
    assert [error.index for error in args[5]] == [0, 1]
