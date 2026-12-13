"""Подтверждение основания посещаемости в существующей области записи журнала."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.schemas.attendance_basis import AttendanceBasisRequest, AttendanceBasisResponse
from app.services.attendance_basis import AttendanceBasisService
from app.services.journal_access import JournalAccess

router = APIRouter(prefix="/journal", tags=["Journal"])


async def get_basis_service(session: LksSessionDep, access: AccessClientDep) -> AttendanceBasisService:
    """Собрать подтверждение через общие identity/access и сессию."""
    return AttendanceBasisService(session, JournalAccess(session, access))


@router.put(
    "/offerings/{offering_id}/attendance-basis",
    operation_id="confirmAttendanceRiskBasis",
    summary="Подтвердить локальное основание посещаемости",
    description=(
        "Teacher своего offering, methodist/admin при обязательном access, только до фиксации. "
        "Происхождение local_confirmation не объявляется данными Тандема. "
        "Для каждого занятия проверяются 30 календарных дней включительно по местной дате журнала; "
        "позже подтверждение доступно только methodist/admin с непустой причиной. "
        "Все строки проверяются до записи, в том числе при неизменном повторе."
    ),
    responses={
        code: {
            "description": title,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, title in (
            (400, "Некорректное основание"),
            (401, "Требуется аутентификация"),
            (403, "Нет прав или ведомость зафиксирована"),
            (409, "Ведомость зафиксирована"),
            (503, "Обязательная зависимость недоступна"),
        )
    },
)
async def confirm_attendance_basis(
    offering_id: UUID,
    data: AttendanceBasisRequest,
    user: CurrentUser,
    service: Annotated[AttendanceBasisService, Depends(get_basis_service)],
) -> list[AttendanceBasisResponse]:
    """Сохранить только проверенные сервером факты текущего журнала."""
    return await service.confirm(user, offering_id, data)
