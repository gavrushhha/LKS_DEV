"""Журнал успеваемости (ТЗ, раздел 6)."""

from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BeforeValidator

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser, User, grade_actor_id
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError, problem_response
from app.core.journal_deps import AttendanceServiceDep, JournalHistoryServiceDep, JournalServiceDep
from app.core.lks_db import LksSessionDep
from app.core.schedule_deps import get_schedule_service
from app.core.summary_deps import JournalSummaryServiceDep
from app.schemas.attendance import (
    AttendanceBulkRequest,
    AttendanceRespectfulRequest,
    AttendanceRespectfulResult,
)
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
from app.schemas.journal_history import AuditRecord as AuditRecordResponse
from app.schemas.journal_history import HistoryFilters
from app.schemas.summary import JournalSummary
from app.services.journal_service import LessonPreconditionFailed, check_scheduled_lesson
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


def _grade_errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        400: "Некорректный запрос",
        403: "Недостаточно прав",
        409: "Конфликт ключа идемпотентности",
        412: "Устаревший ETag",
        422: "Нарушено бизнес-правило",
    }
    return {
        code: {
            "description": descriptions[code],
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
            **({"headers": _ETAG_HEADERS} if code == 412 else {}),
        }
        for code in codes
    }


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
    service: JournalServiceDep,
    group_id: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{0,18}$")] = None,
    teacher_id: UUID | None = None,
    period_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: UUID | None = None,
) -> OfferingList:
    return await service.list_offerings(
        user, group_id=group_id, teacher_id=teacher_id, period_id=period_id, limit=limit, cursor=cursor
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
    service: JournalServiceDep,
    date_from: LessonDate | None = None,
    date_to: LessonDate | None = None,
) -> list[LessonResponse]:
    return await service.list_lessons(user, offering_id, date_from=date_from, date_to=date_to)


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
            (409, "Конфликт состояния: повтор занятия"),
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
    service: JournalServiceDep,
    schedule: Annotated[ScheduleService | None, Depends(get_schedule_service)],
) -> LessonResponse:
    checked_group = None
    if data.schedule_entry_external_id is not None:
        async with session.begin():
            checked_group = await service.require_writable_group(user, offering_id, lock=False)
        await check_scheduled_lesson(schedule, data.schedule_entry_external_id, checked_group, data)
    async with session.begin():
        return await service.create_lesson(user, offering_id, data, checked_group)


@router.patch(
    "/lessons/{lesson_id}",
    operation_id="patchLesson",
    summary="Изменить занятие — тема, тип, домашнее задание",
    description=(
        "Правка возможна в течение 30 дней после даты занятия, далее methodist/admin с объяснением. "
        "Фиксация, подпись и закрытие блокируют правки."
    ),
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
    service: JournalServiceDep,
    if_match: Annotated[str, Header(alias="If-Match", description="Текущий ETag ресурса")],
    request: Request,
    response: Response,
) -> LessonResponse | Response:
    try:
        async with session.begin():
            updated = await service.patch_lesson(user, lesson_id, data, if_match.strip(" \t"))
    except LessonPreconditionFailed as exc:
        problem = problem_response(exc.status_code, exc.code, exc.title, trace_id=request.state.trace_id)
        problem.headers["ETag"] = exc.etag
        return problem
    response.headers["ETag"] = updated.etag
    return updated


async def require_grade_read_access(offering_id: UUID, user: CurrentUser, access: AccessClientDep) -> User:
    """Подтвердить роль и ресурсное право чтения оценок."""
    if not set(user.roles) & {"admin", "methodist", "student", "parent", "curator", "teacher"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на чтение оценок")
    if "teacher" in user.roles:
        grade_actor_id(user)
    await _check_grade_resource(user, offering_id, "read", access)
    return user


async def _check_grade_resource(user: User, offering_id: UUID, action: str, access: AccessClientDep) -> None:
    allowed = await access.has_access(user.id, "offering", str(offering_id), action)
    if allowed is not True:
        raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")


@router.get("/offerings/{offering_id}/grades", operation_id="listGrades", summary="Оценки по дисциплине")
async def list_grades(
    offering_id: UUID,
    access: Annotated[User, Depends(require_grade_read_access)],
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
        offering_id,
        user=access,
        student_id=student_id,
        lesson_id=lesson_id,
        date_from=date_from,
        date_to=date_to,
    )


async def require_grade_write_access(offering_id: UUID, user: CurrentUser, access: AccessClientDep) -> UUID:
    """Подтвердить автора и ресурсное право записи оценок."""
    if not set(user.roles) & {"teacher", "methodist", "admin"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на запись оценок")
    actor_id = grade_actor_id(user)
    await _check_grade_resource(user, offering_id, "write", access)
    return actor_id


@router.post(
    "/offerings/{offering_id}/grades:bulk",
    operation_id="bulkUpsertGrades",
    responses=_grade_errors(400, 409, 422),
    summary="Массовая запись оценок",
)
async def bulk_upsert_grades(
    offering_id: UUID,
    request: GradeBulkRequest,
    user: CurrentUser,
    actor_id: Annotated[UUID, Depends(require_grade_write_access)],
    service: JournalServiceDep,
    idempotency_key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None,
) -> BulkResult:
    """Применить допустимые записи и вернуть сохранённый результат запроса."""
    return await service.bulk_create_grades(
        offering_id, actor_id, idempotency_key, request, actor_roles=user.roles
    )


async def require_grade_patch_access(grade_id: UUID, user: CurrentUser) -> User:
    """Проверить роль и наличие достоверного UUID автора правки."""
    if not set(user.roles) & {"teacher", "methodist", "admin"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на изменение оценки")
    grade_actor_id(user)
    return user


@router.patch(
    "/grades/{grade_id}",
    operation_id="patchGrade",
    responses={200: {"headers": _ETAG_HEADERS}, **_grade_errors(403, 412)},
    summary="Изменить оценку",
)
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


async def require_grade_delete_access(grade_id: UUID, user: CurrentUser) -> User:
    """Проверить роль и подтверждённый идентификатор автора удаления."""
    if not set(user.roles) & {"teacher", "methodist", "admin"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на удаление оценки")
    grade_actor_id(user)
    return user


@router.delete(
    "/grades/{grade_id}",
    operation_id="deleteGrade",
    responses=_grade_errors(403),
    status_code=204,
    summary="Удалить оценку",
)
async def delete_grade(
    grade_id: UUID,
    actor: Annotated[User, Depends(require_grade_delete_access)],
    service: JournalServiceDep,
    reason: Annotated[
        str,
        BeforeValidator(str.strip),
        Query(
            min_length=10,
            max_length=300,
            pattern=r"^[^\x00]*$",
            json_schema_extra={"pattern": r"^[^\u0000]*$"},
            description="Причина после trim: 10–300 символов, без NUL",
        ),
    ],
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
        "недоступная проверка прав — 503. Давность занятия не ограничивает запись; "
        "состояние ведомости и актуальные права проверяются также при replay. Все изменения аудируются."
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
            (422, "Нарушение бизнес-правил"),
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


@router.post(
    "/offerings/{offering_id}/attendance/{attendance_id}/respectful",
    operation_id="markAttendanceRespectful",
    summary="Признать пропуск уважительным по справке",
    description=(
        "Действующие права записи журнала, зачисление студента и открытая ведомость обязательны. "
        "Нужна привязанная отправленная справка с файлом и согласием. "
        "Изменяется только признак уважительности, статус присутствия сохраняется. "
        "Повтор не создаёт дубли аудита и событий; права и состояние проверяются заново."
    ),
    responses={
        **_READ_ERRORS,
        **_grade_errors(400, 409, 422),
        404: {
            "description": "Пропуск дисциплины не найден",
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        },
    },
)
async def mark_attendance_respectful(
    offering_id: UUID,
    attendance_id: UUID,
    data: AttendanceRespectfulRequest,
    user: CurrentUser,
    service: AttendanceServiceDep,
) -> AttendanceRespectfulResult:
    """Подтвердить уважительность существующего пропуска через API журнала."""
    return await service.mark_respectful(offering_id, attendance_id, data.sick_leave_id, user)


@router.get(
    "/offerings/{offering_id}/summary",
    operation_id="getJournalSummary",
    summary="Сводка и БРС",
    description=(
        "Рассчитать текущие показатели по проверенным правилам Тандема и текущим локальным "
        "оценкам/посещаемости после серверного ограничения области. Неизвестный risk возвращается "
        "как null с risk_status=unknown и причиной risk_policy_unconfirmed: "
        "правила риска для конкретных дисциплин ещё не согласованы. "
        "GET не обновляет сохранённый рейтинг ведомости. Неполные данные не превращаются в false; "
        "отсутствующие или несовместимые правила дают отдельную ошибку 503."
    ),
    responses={
        **_READ_ERRORS,
        **_grade_errors(400),
    },
)
async def get_summary(
    offering_id: UUID,
    user: CurrentUser,
    service: JournalSummaryServiceDep,
    student_id: UUID | None = None,
) -> JournalSummary:
    """Авторизовать личную или групповую проекцию до обращения к расчёту."""
    return await service.read(user, offering_id, student_id)


@router.get(
    "/offerings/{offering_id}/history",
    operation_id="getJournalHistory",
    summary="История изменений журнала",
    description=(
        "История своей дисциплины для преподавателя, своих групп для куратора, "
        "а также для методиста и администратора. Сортировка по времени и UUID от новых к старым. "
        "Период задаётся включительно по UTC. Курсор следующей страницы — в заголовке X-Next-Cursor."
    ),
    responses={
        200: {"headers": {"X-Next-Cursor": {"schema": {"type": "string"}}}},
        **_READ_ERRORS,
        **{
            code: {
                "description": title,
                "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
            }
            for code, title in ((400, "Некорректные фильтры или курсор"), (404, "Дисциплина не найдена"))
        },
    },
)
async def get_history(
    offering_id: UUID,
    user: CurrentUser,
    service: JournalHistoryServiceDep,
    response: Response,
    filters: Annotated[HistoryFilters, Query()],
) -> list[AuditRecordResponse]:
    """Получить страницу истории после проверки дисциплины и области групп."""
    page = await service.read(user, offering_id, filters)
    if page.next_cursor is not None:
        response.headers["X-Next-Cursor"] = page.next_cursor
    return page.items
