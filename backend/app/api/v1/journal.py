"""Схемы и операции журнала Т7 и Т8."""

from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app.core.deps import CurrentUser, User
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError, problem_response
from app.core.journal_deps import AttendanceServiceDep, JournalServiceDep
from app.core.lks_db import LksSessionDep
from app.core.schedule_deps import get_schedule_service
from app.repositories.journal_repository import JournalRepository
from app.schemas.attendance import AttendanceBulkRequest
from app.schemas.journal import (
    BulkResult,
    GradeBulkRequest,
    GradePatchRequest,
    GradeResponse,
    LessonCreate,
    LessonDate,
    LessonPatch,
    LessonResponse,
    OfferingList,
)
from app.services.journal_service import JournalService, LessonPreconditionFailed
from app.services.schedule_service import ScheduleService

router = APIRouter(prefix="/journal", tags=["Journal"])


_ETAG_HEADERS = {"ETag": {"schema": {"type": "string"}}}


_READ_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, description in (
        (401, "Требуется аутентификация"),
        (403, "Недостаточно прав"),
        (503, "Сервис недоступен"),
    )
}


async def require_grade_read_access(offering_id: UUID, user: CurrentUser) -> None:
    """Запретить чтение до реализации проверки области доступа в T10.1."""
    # Проверка только роли не подтверждает доступ к конкретным студентам и группе.
    raise ApiError(503, "access_unavailable", "Проверка прав на оценки ещё не настроена")


async def require_grade_write_access(offering_id: UUID, user: CurrentUser) -> UUID:
    """Запретить запись до проверки прав и принадлежности студентов к группе."""
    raise ApiError(503, "access_unavailable", "Проверка прав и состава группы ещё не настроена")


async def require_grade_patch_access(grade_id: UUID, user: CurrentUser) -> User:
    """Проверить роль и наличие достоверного UUID автора правки."""
    if not set(user.roles) & {"teacher", "methodist", "admin"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на изменение оценки")
    try:
        UUID(user.id)
    except ValueError as exc:
        raise ApiError(
            503, "authentication_unavailable", "Идентификатор пользователя не подтверждён"
        ) from exc
    return user


async def require_grade_delete_access(grade_id: UUID, user: CurrentUser) -> User:
    """Проверить роль и подтверждённый идентификатор автора удаления."""
    if not set(user.roles) & {"teacher", "methodist"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на удаление оценки")
    try:
        UUID(user.id)
    except ValueError as exc:
        raise ApiError(
            503, "authentication_unavailable", "Идентификатор пользователя не подтверждён"
        ) from exc
    return user


@router.get(
    "/offerings",
    operation_id="listJournalOfferings",
    summary="Дисциплины, доступные для ведения журнала",
    response_description="Список дисциплин",
    response_model_exclude_unset=True,
    responses=_READ_ERRORS,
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
        **_READ_ERRORS,
        404: {
            "description": "Ресурс не найден",
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        },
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


@router.patch(
    "/lessons/{lesson_id}",
    operation_id="patchLesson",
    summary="Изменить занятие — тема, тип, домашнее задание",
    description="Правка возможна в течение 30 дней после даты занятия, далее только methodist.",
    response_model=LessonResponse,
    response_description="Обновлённое занятие",
    responses={
        200: {"headers": _ETAG_HEADERS},
        **{
            code: {
                "description": description,
                "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
                **({"headers": _ETAG_HEADERS} if code == 412 else {}),
            }
            for code, description in (
                (400, "Некорректный запрос"),
                (401, "Требуется аутентификация"),
                (403, "Недостаточно прав"),
                (404, "Занятие не найдено"),
                (412, "Устаревший ETag, ресурс изменён другим пользователем"),
                (422, "Нарушено бизнес-правило"),
                (503, "Сервис недоступен"),
            )
        },
    },
)
async def patch_lesson(
    lesson_id: UUID,
    data: LessonPatch,
    user: CurrentUser,
    session: LksSessionDep,
    if_match: Annotated[str, Header(alias="If-Match", description="Текущий ETag ресурса")],
    request: Request,
    response: Response,
) -> LessonResponse | Response:
    try:
        async with session.begin():
            updated = await JournalService(JournalRepository(session)).patch_lesson(
                user, lesson_id, data, if_match.strip(" \t")
            )
    except LessonPreconditionFailed as exc:
        problem = problem_response(exc.status_code, exc.code, exc.title, trace_id=request.state.trace_id)
        problem.headers["ETag"] = exc.etag
        return problem
    response.headers["ETag"] = updated.etag
    return updated


@router.get("/offerings/{offering_id}/grades", summary="Оценки по дисциплине")
async def list_grades(
    offering_id: UUID,
    access: Annotated[None, Depends(require_grade_read_access)],
    service: JournalServiceDep,
    student_id: UUID | None = None,
    lesson_id: UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[GradeResponse]:
    """Получить активные оценки с фильтрами студента, занятия и периода."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise ApiError(400, "invalid_period", "Начало периода позже его окончания")
    return await service.list_grades(
        offering_id, student_id=student_id, lesson_id=lesson_id, date_from=date_from, date_to=date_to
    )


@router.post("/offerings/{offering_id}/grades:bulk", summary="Массовая запись оценок")
async def bulk_upsert_grades(
    offering_id: UUID,
    request: GradeBulkRequest,
    user: CurrentUser,
    actor_id: Annotated[UUID, Depends(require_grade_write_access)],
    service: JournalServiceDep,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> BulkResult:
    """Применить допустимые записи и вернуть сохранённый результат запроса."""
    return await service.bulk_create_grades(
        offering_id, actor_id, idempotency_key, request, actor_roles=user.roles
    )


@router.patch("/grades/{grade_id}", summary="Изменить оценку")
async def patch_grade(
    grade_id: UUID,
    request: GradePatchRequest,
    response: Response,
    actor: Annotated[User, Depends(require_grade_patch_access)],
    service: JournalServiceDep,
    if_match: Annotated[str, Header(alias="If-Match")],
) -> GradeResponse:
    """Изменить значение оценки с контролем версии и комментарием."""
    grade = await service.patch_grade(grade_id, actor, request, if_match)
    response.headers["ETag"] = grade.etag
    return grade


@router.delete("/grades/{grade_id}", status_code=204, summary="Удалить оценку")
async def delete_grade(
    grade_id: UUID,
    actor: Annotated[User, Depends(require_grade_delete_access)],
    service: JournalServiceDep,
    reason: Annotated[str, Query(min_length=3, max_length=300)],
) -> None:
    """Мягко удалить оценку и сохранить причину в аудите."""
    await service.delete_grade(grade_id, actor, reason)


@router.post(
    "/offerings/{offering_id}/attendance:bulk",
    operation_id="bulkUpsertAttendance",
    summary="Массовая отметка посещаемости",
    description=(
        "До 200 записей за вызов, идемпотентно по Idempotency-Key. "
        "Требуются право записи в дисциплину через access и занятие этой дисциплины. "
        "Преподаватель ведёт только свою дисциплину. Отказ в доступе — 403, "
        "недоступная проверка прав — 503."
    ),
    response_description="Результат",
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректный запрос"),
            (401, "Требуется аутентификация"),
            (403, "Недостаточно прав или ведомость закрыта"),
            (404, "Дисциплина или занятие не найдено"),
            (409, "Ключ использован для другого запроса"),
            (503, "Зависимость недоступна"),
        )
    },
)
async def bulk_upsert_attendance(
    offering_id: UUID,
    request: AttendanceBulkRequest,
    user: CurrentUser,
    service: AttendanceServiceDep,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> BulkResult:
    """Применить до 200 отметок одного занятия с частичными ошибками."""
    return await service.bulk_upsert(offering_id, user, idempotency_key, request)


@router.get("/offerings/{offering_id}/summary", summary="Сводка и БРС")
async def get_summary(offering_id: str) -> dict[str, object]:
    """TODO(T11.3)."""
    raise NotImplementedError(offering_id)


@router.get("/offerings/{offering_id}/history", summary="История изменений")
async def get_history(offering_id: str) -> list[dict[str, object]]:
    """TODO(T10.3)."""
    raise NotImplementedError(offering_id)
