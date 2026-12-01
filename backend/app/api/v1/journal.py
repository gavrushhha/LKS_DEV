"""Журнал успеваемости (ТЗ, раздел 6)."""

from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query

from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import LessonResponse, OfferingList
from app.services.journal_service import JournalService

router = APIRouter(prefix="/journal", tags=["Journal"])


def _problem(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }


@router.get(
    "/offerings",
    operation_id="listJournalOfferings",
    summary="Дисциплины, доступные для ведения журнала",
    response_model_exclude_unset=True,
)
async def list_offerings(
    user: CurrentUser,
    session: LksSessionDep,
    group_id: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{0,18}$")] = None,
    teacher_id: UUID | None = None,
    period_id: UUID | None = None,
) -> OfferingList:
    return await JournalService(JournalRepository(session)).list_offerings(
        user, group_id=group_id, teacher_id=teacher_id, period_id=period_id
    )


@router.get(
    "/offerings/{offering_id}/lessons",
    operation_id="listLessons",
    summary="Занятия журнала по дисциплине",
    responses={403: _problem("Недостаточно прав"), 404: _problem("Дисциплина не найдена")},
)
async def list_lessons(
    user: CurrentUser,
    session: LksSessionDep,
    offering_id: UUID,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[LessonResponse]:
    return await JournalService(JournalRepository(session)).list_lessons(
        user, offering_id, date_from=date_from, date_to=date_to
    )


@router.post("/offerings/{offering_id}/lessons", status_code=201, summary="Создать занятие")
async def create_lesson(offering_id: str) -> dict[str, object]:
    """TODO(T7.3): проверка пары через модуль расписания, флаг extra."""
    raise NotImplementedError(offering_id)


@router.patch("/lessons/{lesson_id}", summary="Изменить занятие")
async def patch_lesson(lesson_id: str) -> dict[str, object]:
    """TODO(T7.4): окно 30 дней, If-Match."""
    raise NotImplementedError(lesson_id)


@router.get("/offerings/{offering_id}/grades", summary="Оценки по дисциплине")
async def list_grades(offering_id: str) -> list[dict[str, object]]:
    """TODO(T8.1)."""
    raise NotImplementedError(offering_id)


@router.post("/offerings/{offering_id}/grades:bulk", summary="Массовая запись оценок")
async def bulk_upsert_grades(offering_id: str) -> dict[str, object]:
    """TODO(T8.2): Idempotency-Key, частичный успех, до 500 записей."""
    raise NotImplementedError(offering_id)


@router.patch("/grades/{grade_id}", summary="Изменить оценку")
async def patch_grade(grade_id: str) -> dict[str, object]:
    """TODO(T8.3): обязательный комментарий через 24 ч и при понижении."""
    raise NotImplementedError(grade_id)


@router.delete("/grades/{grade_id}", status_code=204, summary="Удалить оценку")
async def delete_grade(grade_id: str) -> None:
    """TODO(T8.4): мягкое удаление с причиной."""
    raise NotImplementedError(grade_id)


@router.post("/offerings/{offering_id}/attendance:bulk", summary="Массовая отметка посещаемости")
async def bulk_upsert_attendance(offering_id: str) -> dict[str, object]:
    """TODO(T9.1): до 200 записей."""
    raise NotImplementedError(offering_id)


@router.get("/offerings/{offering_id}/summary", summary="Сводка и БРС")
async def get_summary(offering_id: str) -> dict[str, object]:
    """TODO(T11.3)."""
    raise NotImplementedError(offering_id)


@router.get("/offerings/{offering_id}/history", summary="История изменений")
async def get_history(offering_id: str) -> list[dict[str, object]]:
    """TODO(T10.3)."""
    raise NotImplementedError(offering_id)
