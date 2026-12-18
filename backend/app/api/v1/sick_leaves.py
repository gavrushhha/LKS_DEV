"""Личные справки о болезни: создание, загрузка, отправка и чтение."""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.lks_db import LksSessionDep
from app.integrations.sick_leave_files import SickLeaveFiles, get_sick_leave_files
from app.integrations.sick_leave_recipients import FileSickLeaveDirectory
from app.schemas.sick_leave import (
    SickLeaveAbsenceList,
    SickLeaveCreate,
    SickLeaveCreated,
    SickLeaveList,
    SickLeaveResult,
    SickLeaveStaffBrief,
    SickLeaveStaffFull,
    SickLeaveStaffList,
    SickLeaveSubmit,
)
from app.services.sick_leave import SickLeaveService
from app.services.sick_leave_staff import SickLeaveStaffService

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


async def _prevent_caching(response: Response) -> None:
    """Не сохранять медицинские карточки и подписанные формы в HTTP-кэше."""
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/sick-leaves", tags=["Sick leaves"], responses=_ERRORS, dependencies=[Depends(_prevent_caching)]
)


def get_sick_leave_service(
    session: LksSessionDep,
    access: AccessClientDep,
    files: Annotated[SickLeaveFiles, Depends(get_sick_leave_files)],
) -> SickLeaveService:
    """Собрать сервис из зависимостей запроса."""
    return SickLeaveService(session, access, files)


ServiceDep = Annotated[SickLeaveService, Depends(get_sick_leave_service)]


def get_sick_leave_staff_service(
    session: LksSessionDep,
    access: AccessClientDep,
    files: Annotated[SickLeaveFiles, Depends(get_sick_leave_files)],
) -> SickLeaveStaffService:
    """Собрать сотрудническую область без загрузки назначений в личных запросах."""
    return SickLeaveStaffService(
        session, access, files, FileSickLeaveDirectory(settings.sick_leave_recipient_bindings_file)
    )


StaffDep = Annotated[SickLeaveStaffService, Depends(get_sick_leave_staff_service)]
GroupFilter = Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"^[^\u0000]+$")]


def _own_filter(group_id: str | None) -> None:
    if group_id is not None:
        raise ApiError(400, "invalid_sick_leave_scope", "Фильтр группы доступен только в scope=group")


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


@router.get("", operation_id="listSickLeaves", summary="Получить справки в своей области")
async def list_sick_leaves(
    user: CurrentUser,
    service: ServiceDep,
    staff: StaffDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: UUID | None = None,
    scope: Literal["own", "group"] = "own",
    group_id: GroupFilter = None,
) -> SickLeaveList | SickLeaveStaffList:
    """Прочитать личную область либо отправленные справки в области сотрудника."""
    if scope == "group":
        return await staff.list(user, group_id, limit, cursor)
    _own_filter(group_id)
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


@router.get("/{sick_leave_id}", operation_id="getSickLeave", summary="Получить справку в своей области")
async def get_sick_leave(
    sick_leave_id: UUID,
    user: CurrentUser,
    service: ServiceDep,
    staff: StaffDep,
    scope: Literal["own", "group"] = "own",
    group_id: GroupFilter = None,
) -> SickLeaveResult | SickLeaveStaffFull | SickLeaveStaffBrief:
    """Получить личную, полную сотрудническую или ограниченную преподавательскую карточку."""
    if scope == "group":
        return await staff.get(user, sick_leave_id, group_id)
    _own_filter(group_id)
    return await service.get(user, sick_leave_id)


@router.get(
    "/{sick_leave_id}/file",
    operation_id="downloadSickLeaveFile",
    response_class=Response,
    summary="Скачать файл справки с проверкой доступа и аудитом",
    responses={
        200: {
            "description": "Проверенный файл отправленной справки",
            "content": {
                mime: {"schema": {"type": "string", "format": "binary"}}
                for mime in ("application/pdf", "image/jpeg", "image/png")
            },
        }
    },
)
async def download_sick_leave_file(
    sick_leave_id: UUID,
    user: CurrentUser,
    service: ServiceDep,
    staff: StaffDep,
    scope: Literal["own", "group"] = "own",
    group_id: GroupFilter = None,
) -> Response:
    """Выдать байты вложением только после успешного аудита, без ссылок на S3."""
    if scope == "group":
        content, media_type = await staff.download(user, sick_leave_id, group_id)
    else:
        _own_filter(group_id)
        content, media_type = await service.download(user, sick_leave_id)
    suffix = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}[media_type]
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="sick-leave-{sick_leave_id}.{suffix}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
