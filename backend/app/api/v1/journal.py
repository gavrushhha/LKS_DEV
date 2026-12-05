"""Журнал успеваемости (ТЗ, раздел 6)."""

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response

from app.core.deps import CurrentUser, User
from app.core.errors import ApiError
from app.core.journal_deps import JournalServiceDep
from app.schemas.journal import BulkResult, GradeBulkRequest, GradePatchRequest, GradeResponse

router = APIRouter(prefix="/journal", tags=["Journal"])


@router.get("/offerings", summary="Дисциплины для ведения журнала")
async def list_offerings() -> dict[str, object]:
    """TODO(T7.1)."""
    raise NotImplementedError


@router.get("/offerings/{offering_id}/lessons", summary="Занятия по дисциплине")
async def list_lessons(offering_id: str) -> list[dict[str, object]]:
    """TODO(T7.2)."""
    raise NotImplementedError(offering_id)


@router.post("/offerings/{offering_id}/lessons", status_code=201, summary="Создать занятие")
async def create_lesson(offering_id: str) -> dict[str, object]:
    """TODO(T7.3): проверка пары через модуль расписания, флаг extra."""
    raise NotImplementedError(offering_id)


@router.patch("/lessons/{lesson_id}", summary="Изменить занятие")
async def patch_lesson(lesson_id: str) -> dict[str, object]:
    """TODO(T7.4): окно 30 дней, If-Match."""
    raise NotImplementedError(lesson_id)


async def require_grade_read_access(offering_id: UUID, user: CurrentUser) -> None:
    """Запретить чтение до реализации проверки области доступа в T10.1."""
    # Проверка только роли не подтверждает доступ к конкретным студентам и группе.
    raise ApiError(503, "access_unavailable", "Проверка прав на оценки ещё не настроена")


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


async def require_grade_write_access(offering_id: UUID, user: CurrentUser) -> UUID:
    """Запретить запись до проверки прав и принадлежности студентов к группе."""
    raise ApiError(503, "access_unavailable", "Проверка прав и состава группы ещё не настроена")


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


@router.delete("/grades/{grade_id}", status_code=204, summary="Удалить оценку")
async def delete_grade(
    grade_id: UUID,
    actor: Annotated[User, Depends(require_grade_delete_access)],
    service: JournalServiceDep,
    reason: Annotated[str, Query(min_length=3, max_length=300)],
) -> None:
    """Мягко удалить оценку и сохранить причину в аудите."""
    await service.delete_grade(grade_id, actor, reason)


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
