"""Сервис чтения оценок журнала."""

from datetime import date
from hashlib import sha256
from uuid import UUID

from app.core.errors import ApiError
from app.repositories.journal_repository import JournalRepository
from app.schemas.common import Ref
from app.schemas.journal import GradeResponse


async def resolve_student_names(student_ids: set[UUID]) -> dict[UUID, str]:
    """Ожидать интеграцию справочника студентов для отображения имён."""
    if student_ids:
        raise ApiError(503, "student_directory_unavailable", "Справочник студентов ещё не подключён")
    return {}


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
        return [
            GradeResponse(
                id=grade.id,
                offering_id=grade.offering_id,
                lesson_id=grade.lesson_id,
                student=Ref(id=str(grade.student_id), name=names[grade.student_id]),
                value=grade.value,
                grade_type=grade.grade_type,
                weight=float(grade.weight),
                comment=grade.comment,
                created_at=grade.created_at,
                updated_at=grade.updated_at,
                etag='"' + sha256(f"{grade.id}:{grade.updated_at.isoformat()}".encode()).hexdigest() + '"',
            )
            for grade in grades
        ]
