"""Личные справки о болезни: создание, загрузка, отправка и чтение."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.integrations.sick_leave_files import SickLeaveFiles, get_sick_leave_files
from app.schemas.sick_leave import (
    SickLeaveAbsenceList,
    SickLeaveCreate,
    SickLeaveCreated,
    SickLeaveList,
    SickLeaveResult,
    SickLeaveSubmit,
)
from app.services.sick_leave import SickLeaveService

_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {
            PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}},
        },
    }
    for code, description in (
        (400, "Некорректные данные"),
        (401, "Требуется аутентификация"),
        (403, "Нет прав или явного согласия"),
        (404, "Справка не найдена"),
        (409, "Файл отсутствует или не соответствует заявленным параметрам"),
        (413, "Файл превышает допустимый размер"),
        (503, "Зависимость недоступна"),
    )
}
router = APIRouter(prefix="/sick-leaves", tags=["Sick leaves"], responses=_ERRORS)


def get_sick_leave_service(
    session: LksSessionDep,
    access: AccessClientDep,
    files: Annotated[SickLeaveFiles, Depends(get_sick_leave_files)],
) -> SickLeaveService:
    """Собрать сервис из зависимостей запроса."""
    return SickLeaveService(session, access, files)


ServiceDep = Annotated[SickLeaveService, Depends(get_sick_leave_service)]


@router.post(
    "", status_code=201, operation_id="createSickLeave", summary="Создать справку и получить форму загрузки"
)
async def create_sick_leave(
    data: SickLeaveCreate, user: CurrentUser, service: ServiceDep
) -> SickLeaveCreated:
    """Создать собственную справку с согласием на обработку."""
    return await service.create(user, data)


@router.post("/{sick_leave_id}/submit", operation_id="submitSickLeave", summary="Отправить свою справку")
async def submit_sick_leave(
    sick_leave_id: UUID,
    user: CurrentUser,
    service: ServiceDep,
    data: SickLeaveSubmit | None = None,
) -> SickLeaveResult:
    """Проверить загруженный файл и отправить справку с явным согласием."""
    return await service.submit(user, sick_leave_id, data)


@router.get("", operation_id="listSickLeaves", summary="Получить свои справки")
async def list_sick_leaves(
    user: CurrentUser,
    service: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: UUID | None = None,
) -> SickLeaveList:
    """Прочитать страницу собственных справок без ссылок на файлы."""
    return await service.list(user, limit, cursor)


@router.get(
    "/{sick_leave_id}/absences",
    operation_id="listSickLeaveAbsences",
    summary="Подобрать свои пропуски за период справки",
)
async def list_sick_leave_absences(
    sick_leave_id: UUID,
    user: CurrentUser,
    service: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: UUID | None = None,
) -> SickLeaveAbsenceList:
    """Получить активные пропуски текущего студента и состояние их привязки."""
    return await service.absences(user, sick_leave_id, limit, cursor)


@router.get("/{sick_leave_id}", operation_id="getSickLeave", summary="Получить свою справку")
async def get_sick_leave(sick_leave_id: UUID, user: CurrentUser, service: ServiceDep) -> SickLeaveResult:
    """Получить личную карточку справки."""
    return await service.get(user, sick_leave_id)
