"""Каталог видов отчётов."""

from typing import Any

from fastapi import APIRouter, Depends

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.schemas.reports import ReportTypeInfo
from app.services.report_catalog import list_report_types

router = APIRouter(
    prefix="/reports",
    tags=["Reports"],
    dependencies=[Depends(require_roles("teacher", "methodist", "admin"))],
)


_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, description in (
        (401, "Требуется аутентификация"),
        (403, "Недостаточно прав"),
        (503, "Проверка доступа недоступна"),
    )
}


@router.get("/types", operation_id="listReportTypes", summary="Каталог видов отчётов", responses=_ERRORS)
async def report_types(user: CurrentUser, access: AccessClientDep) -> list[ReportTypeInfo]:
    """Проверить разрешение на каталог и вернуть его содержимое."""
    if not await access.has_access(user.id, "reports", "catalog", "read"):
        raise ApiError(403, "insufficient_scope", "Нет доступа к каталогу отчётов")
    return list_report_types()
