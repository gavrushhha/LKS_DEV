"""Каталог видов отчётов."""

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.lks_db import LksSessionDep
from app.core.report_deps import ReportDataServiceDep
from app.domain.report_types import ReportFormat
from app.models.report_job import ReportJob
from app.repositories.report_jobs import ReportJobRepository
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
    request: ReportExportRequest, user: CurrentUser, service: ReportDataServiceDep, http: Request
) -> Response:
    """Проверить область данных и сформировать небольшой отчёт."""
    try:
        async with asyncio.timeout(30):
            rows = await service.build(user, request.type, request.params)
            if len(rows) > 2000:
                sessions = getattr(http.app.state, "db_sessions", None)
                if sessions is None or not getattr(http.app.state, "report_worker_available", False):
                    raise ApiError(503, "report_async_unavailable", "Фоновая выгрузка пока недоступна")
                try:
                    owner_id = UUID(user.id)
                except ValueError as exc:
                    raise ApiError(503, "authentication_unavailable", "Личность не подтверждена") from exc
                async with sessions() as session:
                    job = await ReportJobRepository(session).enqueue(owner_id, request)
                from fastapi.responses import JSONResponse

                return JSONResponse(status_code=202, content={"job_id": str(job.id), "status": job.status})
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


async def _owned_job(job_id: UUID, user_id: str, session: LksSessionDep) -> ReportJob:
    try:
        owner_id = UUID(user_id)
    except ValueError as exc:
        raise ApiError(503, "authentication_unavailable", "Личность владельца не подтверждена") from exc
    query = select(ReportJob).where(ReportJob.id == job_id, ReportJob.owner_id == owner_id)
    job = await session.scalar(query)
    if job is None:
        raise ApiError(404, "report_job_not_found", "Задание не найдено")
    return job


@router.get("/jobs/{job_id}", operation_id="getReportJob", summary="Состояние задания отчёта")
async def get_report_job(job_id: UUID, user: CurrentUser, session: LksSessionDep) -> dict[str, Any]:
    """Показать владельцу состояние и срок хранения результата."""
    job = await _owned_job(job_id, user.id, session)
    return {"id": job.id, "status": job.status, "error_code": job.error_code, "expires_at": job.expires_at}


@router.get("/jobs/{job_id}/download", operation_id="downloadReportJob", summary="Скачать готовый отчёт")
async def download_report_job(
    job_id: UUID, user: CurrentUser, session: LksSessionDep, service: ReportDataServiceDep, request: Request
) -> Response:
    """Проверить владельца, TTL и актуальный доступ перед выдачей файла."""
    job = await _owned_job(job_id, user.id, session)
    if job.status != "done" or job.file_key is None or job.expires_at is None:
        raise ApiError(409, "report_job_not_ready", "Отчёт ещё не готов")
    if job.expires_at <= datetime.now(UTC):
        raise ApiError(410, "report_expired", "Срок хранения отчёта истёк")
    parameters = ReportExportRequest.model_validate(job.request)
    await service.build(user, parameters.type, parameters.params)
    files = getattr(request.app.state, "statement_files", None)
    if files is None:
        raise ApiError(503, "report_files_unavailable", "Хранилище отчётов не настроено")
    content = await files.get(job.file_key)
    media = "application/pdf" if parameters.format == ReportFormat.PDF else (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return Response(content, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{parameters.type.value}.{parameters.format.value}"'
    })
