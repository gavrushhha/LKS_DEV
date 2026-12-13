"""Авторизация и чтение личной зачётки."""

from collections import defaultdict
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.models.gradebook import GradebookEntry
from app.repositories.gradebook_repository import GradebookRead, GradebookReadScope, GradebookRepository
from app.schemas.gradebook import (
    GradebookAssessment,
    GradebookDisciplineDetail,
    GradebookPublicationState,
    GradebookResult,
    GradebookSemester,
    GradebookSemesterDetail,
    GradebookSemesterList,
)


def _read_scope(user: User, student_id: UUID) -> GradebookReadScope:
    roles = set(user.roles)
    if "admin" in roles:
        return GradebookReadScope(True, frozenset(), None)
    try:
        personal = ("student" in roles and UUID(user.id) == student_id) or (
            "parent" in roles and student_id in {UUID(child) for child in user.schedule_child_ids}
        )
        teacher_id = UUID(user.id) if "teacher" in roles else None
    except ValueError as exc:
        raise ApiError(503, "authentication_unavailable", "Учебная область личности не подтверждена") from exc
    groups = set(user.schedule_group_ids) if "curator" in roles else set()
    if "methodist" in roles:
        groups.update(user.managed_group_ids)
    if not (personal or groups or teacher_id is not None):
        raise ApiError(403, "insufficient_scope", "Нет доступа к зачётке")
    return GradebookReadScope(personal, frozenset(groups), teacher_id)


def _course(entries: list[GradebookEntry]) -> int | None:
    courses = {entry.course for entry in entries if entry.course is not None}
    return next(iter(courses)) if len(courses) == 1 else None


def _assessment(entry: GradebookEntry) -> GradebookAssessment:
    result = None
    if entry.publication_state == "published" and entry.result_value is not None:
        result = GradebookResult(
            value=entry.result_value, positive=entry.result_positive, date=entry.result_date
        )
    return GradebookAssessment(
        id=entry.id,
        discipline_id=entry.discipline_id,
        discipline_name=entry.discipline_name,
        control_form=entry.control_form,
        hours=entry.hours,
        credits=entry.credits,
        teachers=entry.teachers,
        publication_state=GradebookPublicationState(entry.publication_state),
        status_label="На исправлении" if entry.publication_state == "correcting" else None,
        result=result,
    )


class GradebookService:
    """Зачётка в подтверждённой области с ресурсной проверкой."""

    def __init__(self, repository: GradebookRepository, access: AccessClient) -> None:
        """Принять общий репозиторий и источник ресурсных решений."""
        self._repository = repository
        self._access = access

    async def _read(
        self,
        user: User,
        student_id: UUID,
        *,
        semester: int | None = None,
        discipline_id: str | None = None,
    ) -> GradebookRead:
        scope = _read_scope(user, student_id)
        if not await self._access.has_access(user.id, "gradebook", str(student_id), "read"):
            raise ApiError(403, "insufficient_scope", "Нет доступа к зачётке")
        result = await self._repository.read(
            student_id, scope, semester=semester, discipline_id=discipline_id
        )
        if result is None and not scope.all_student_data:
            raise ApiError(403, "insufficient_scope", "Нет доступа к зачётке")
        if result is None or (not result.entries and (semester is not None or not result.has_snapshot)):
            raise ApiError(404, "not_found", "Запрошенные данные зачётки не найдены")
        return result

    async def list_semesters(self, user: User, student_id: UUID) -> GradebookSemesterList:
        """Получить список доступных семестров."""
        result = await self._read(user, student_id)
        semesters: dict[int, list[GradebookEntry]] = defaultdict(list)
        for entry in result.entries:
            semesters[entry.semester].append(entry)
        return GradebookSemesterList(
            student_id=student_id,
            book_number=result.book_number,
            semesters=[
                GradebookSemester(semester=semester, course=_course(entries))
                for semester, entries in semesters.items()
            ],
        )

    async def semester(self, user: User, student_id: UUID, semester: int) -> GradebookSemesterDetail:
        """Получить аттестации семестра."""
        result = await self._read(user, student_id, semester=semester)
        return GradebookSemesterDetail(
            student_id=student_id,
            book_number=result.book_number,
            semester=semester,
            course=_course(result.entries),
            assessments=[_assessment(entry) for entry in result.entries],
        )

    async def discipline(
        self, user: User, student_id: UUID, semester: int, discipline_id: str
    ) -> GradebookDisciplineDetail:
        """Получить аттестации дисциплины в выбранном семестре."""
        result = await self._read(user, student_id, semester=semester, discipline_id=discipline_id)
        return GradebookDisciplineDetail(
            student_id=student_id,
            book_number=result.book_number,
            semester=semester,
            course=_course(result.entries),
            discipline_id=discipline_id,
            assessments=[_assessment(entry) for entry in result.entries],
        )
