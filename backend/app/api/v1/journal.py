"""Журнал успеваемости (ТЗ, раздел 6)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.core.schedule_deps import get_schedule_service
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import LessonCreate, LessonDate, LessonResponse, OfferingList
from app.services.journal_service import JournalService
from app.services.schedule_service import ScheduleService

router = APIRouter(prefix="/journal", tags=["Journal"])


@router.get(
    "/offerings",
    operation_id="listJournalOfferings",
    summary="Дисциплины, доступные для ведения журнала",
    response_description="Список дисциплин",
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
    response_description="Список занятий",
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in ((403, "Недостаточно прав"), (404, "Ресурс не найден"))
    },
)
async def list_lessons(
    offering_id: UUID,
    user: CurrentUser,
    session: LksSessionDep,
    date_from: LessonDate | None = None,
    date_to: LessonDate | None = None,
) -> list[LessonResponse]:
    return await JournalService(JournalRepository(session)).list_lessons(
        user, offering_id, date_from=date_from, date_to=date_to
    )


@router.post(
    "/offerings/{offering_id}/lessons",
    operation_id="createLesson",
    summary="Создать занятие в журнале",
    status_code=201,
    response_description="Занятие создано",
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректный запрос"),
            (401, "Требуется аутентификация"),
            (403, "Недостаточно прав"),
            (404, "Дисциплина не найдена"),
            (409, "Конфликт состояния: дубль, закрытая ведомость"),
            (422, "Нарушено бизнес-правило"),
            (503, "Источник данных недоступен"),
        )
    },
)
async def create_lesson(
    offering_id: UUID,
    data: LessonCreate,
    user: CurrentUser,
    session: LksSessionDep,
    schedule: Annotated[ScheduleService | None, Depends(get_schedule_service)],
) -> LessonResponse:
    async with session.begin():
        return await JournalService(JournalRepository(session)).create_lesson(
            user, offering_id, data, schedule
        )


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
