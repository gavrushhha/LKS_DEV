"""Сервис чтения оценок журнала."""

import json
from datetime import date
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.rules import grade_etag
from app.models.journal import Grade
from app.repositories.journal_repository import JournalRepository
from app.schemas.common import Ref
from app.schemas.journal import (
    BulkError,
    BulkResult,
    GradeBulkItem,
    GradeBulkRequest,
    GradePatchRequest,
    GradeResponse,
)


async def resolve_student_names(student_ids: set[UUID]) -> dict[UUID, str]:
    """Ожидать интеграцию справочника студентов для отображения имён."""
    if student_ids:
        raise ApiError(503, "student_directory_unavailable", "Справочник студентов ещё не подключён")
    return {}


def _grade_response(grade: Grade, name: str) -> GradeResponse:
    """Преобразовать оценку и имя студента в ответ API."""
    return GradeResponse(
        id=grade.id,
        offering_id=grade.offering_id,
        lesson_id=grade.lesson_id,
        student=Ref(id=str(grade.student_id), name=name),
        value=grade.value,
        grade_type=grade.grade_type,
        weight=float(grade.weight),
        comment=grade.comment,
        created_at=grade.created_at,
        updated_at=grade.updated_at,
        etag=grade_etag(grade.id, grade.updated_at),
    )


class JournalService:
    """Чтение оценок с преобразованием в контракт API."""

    def __init__(self, repository: JournalRepository) -> None:
        """Принять репозиторий журнала."""
        self._repository = repository

    async def list_grades(
        self,
        offering_id: UUID,
        *,
        student_id: UUID | None = None,
        lesson_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[GradeResponse]:
        """Прочитать оценки и добавить данные студентов."""
        grades = await self._repository.list_grades(
            offering_id, student_id=student_id, lesson_id=lesson_id, date_from=date_from, date_to=date_to
        )
        names = await resolve_student_names({grade.student_id for grade in grades})
        return [_grade_response(grade, names[grade.student_id]) for grade in grades]

    async def patch_grade(
        self, grade_id: UUID, actor: User, request: GradePatchRequest, if_match: str
    ) -> GradeResponse:
        """Изменить оценку и подготовить ответ в одной транзакции."""
        async with self._repository.transaction():
            grade = await self._repository.patch_grade(
                grade_id,
                UUID(actor.id),
                request.value,
                request.comment,
                if_match,
                actor.roles,
                comment_provided="comment" in request.model_fields_set,
            )
            names = await resolve_student_names({grade.student_id})
            return _grade_response(grade, names[grade.student_id])

    async def delete_grade(self, grade_id: UUID, actor: User, reason: str) -> None:
        """Удалить оценку и записать аудит в единой транзакции."""
        reason = reason.strip()
        if len(reason) < 3 or len(reason) > 300:
            raise ApiError(422, "business_rule_violation", "Причина должна содержать от 3 до 300 символов")
        async with self._repository.transaction():
            await self._repository.delete_grade(grade_id, UUID(actor.id), actor.roles, reason)

    async def bulk_create_grades(
        self,
        offering_id: UUID,
        actor_id: UUID,
        key: UUID,
        request: GradeBulkRequest,
        *,
        actor_roles: tuple[str, ...] = (),
    ) -> BulkResult:
        """Проверить отдельные записи и передать сохранение в репозиторий."""
        payload = json.dumps(
            request.model_dump(mode="json", warnings=False),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=True,
        )
        fingerprint = sha256(payload.encode("utf-8")).hexdigest()
        items: list[tuple[int, GradeBulkItem]] = []
        errors: list[BulkError] = []
        for index, raw in enumerate(request.items):
            try:
                item = GradeBulkItem.model_validate(raw)
                if not item.weight.is_finite() or not (Decimal("0") <= item.weight <= Decimal("99.99")):
                    raise ValueError("Вес вне диапазона")
                exponent = item.weight.as_tuple().exponent
                if isinstance(exponent, int) and exponent < -2:
                    raise ValueError("Слишком много знаков после запятой")
            except (ValidationError, ValueError):
                errors.append(
                    BulkError(index=index, code="invalid_grade", message="Некорректные данные оценки")
                )
                continue
            items.append((index, item))
        return await self._repository.bulk_create_grades(
            offering_id, actor_id, key, fingerprint, items, errors, actor_roles=actor_roles
        )
