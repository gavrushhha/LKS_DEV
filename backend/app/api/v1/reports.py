"""Каталог видов отчётов."""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Response
from starlette.concurrency import run_in_threadpool

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.report_deps import ReportDataServiceDep
from app.domain.report_types import ReportFormat
from app.schemas.reports import ReportExportRequest, ReportTypeInfo
from app.services.report_catalog import list_report_types
from app.services.report_export import render_report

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


@router.post(
    "/export",
    operation_id="exportReport",
    summary="Сформировать отчёт",
    responses={
        **_ERRORS,
        422: {
            "description": "Некорректные или неподдерживаемые параметры",
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        },
        504: {"description": "Превышено время формирования отчёта"},
    },
)
async def export_report(
    request: ReportExportRequest, user: CurrentUser, service: ReportDataServiceDep
) -> Response:
    """Проверить область данных и сформировать небольшой отчёт."""
    try:
        async with asyncio.timeout(30):
            rows = await service.build(user, request.type, request.params)
            if len(rows) > 2000:
                raise ApiError(503, "report_async_unavailable", "Фоновая выгрузка пока недоступна")
            content = await run_in_threadpool(render_report, request.type, request.format, rows)
    except TimeoutError as exc:
        raise ApiError(504, "report_timeout", "Превышено время формирования отчёта") from exc
    media = "application/pdf" if request.format == ReportFormat.PDF else (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    filename = f"{request.type.value}.{request.format.value}"
    return Response(
        content=content,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
