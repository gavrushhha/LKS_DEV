"""Каталог, формирование и скачивание отчётов."""

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.deps import CurrentUser, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.lks_db import LksSessionDep
from app.core.report_deps import ReportDataServiceDep, workload_configured
from app.domain.report_types import ReportFormat
from app.models.report_job import ReportJob
from app.models.report_schedule import ReportSchedule
from app.repositories.report_jobs import ReportJobRepository
from app.schemas.reports import (
    ReportExportRequest,
    ReportJobAccepted,
    ReportJobInfo,
    ReportScheduleCreate,
    ReportScheduleCreated,
    ReportTypeInfo,
)
from app.services.report_catalog import list_report_types
from app.services.report_data import REPORT_ROLES
from app.services.report_export import render_report

router = APIRouter(
    prefix="/reports",
    tags=["Reports"],
    dependencies=[Depends(require_roles(*REPORT_ROLES))],
)

_SYNC_TIMEOUT_SECONDS = 30
_BINARY_RESPONSE = {
    "description": "Файл отчёта",
    "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
    "content": {
        report_format.media_type: {"schema": {"type": "string", "format": "binary"}}
        for report_format in ReportFormat
    },
}


def _problem(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }


_ACCESS_ERRORS: dict[int | str, dict[str, Any]] = {
    401: _problem("Требуется аутентификация"),
    403: _problem("Недостаточно прав"),
    503: _problem("Проверка доступа недоступна"),
}
_BAD_REQUEST = _problem("Некорректные параметры запроса")
_UNSUPPORTED_PARAMETERS = _problem("Неподдерживаемые параметры отчёта")
_NOT_FOUND = _problem("Задание не найдено")


@router.get(
    "/types",
    operation_id="listReportTypes",
    summary="Каталог видов отчётов",
    description="Доступен teacher, methodist и admin при наличии права reports/catalog/read.",
    responses=_ACCESS_ERRORS,
)
async def report_types(user: CurrentUser, access: AccessClientDep, http: Request) -> list[ReportTypeInfo]:
    """Проверить разрешение на каталог и вернуть его содержимое."""
    if not await access.has_access(user.id, "reports", "catalog", "read"):
        raise ApiError(403, "insufficient_scope", "Нет доступа к каталогу отчётов")
    return list_report_types(include_workload=workload_configured(http.app))


@router.post(
    "/export",
    operation_id="exportReport",
    summary="Сформировать отчёт",
    description="Фильтр по датам не поддерживается. Нагрузка выгружается за учебный период дисциплины.",
    response_class=Response,
    responses={
        **_ACCESS_ERRORS,
        200: _BINARY_RESPONSE,
        202: {
            "description": "Задание поставлено в очередь или уже выполняется",
            "model": ReportJobAccepted,
        },
        400: _BAD_REQUEST,
        422: _UNSUPPORTED_PARAMETERS,
        503: _problem("Источник, проверка доступа или фоновая выгрузка недоступны"),
        504: _problem("Превышено время формирования отчёта"),
    },
)
async def export_report(
    request: ReportExportRequest, user: CurrentUser, service: ReportDataServiceDep, http: Request
) -> Response:
    """Проверить область данных и сформировать небольшой отчёт."""
    try:
        async with asyncio.timeout(_SYNC_TIMEOUT_SECONDS):
            count = await service.estimate(user, request.type, request.params)
            rows = await service.build(user, request.type, request.params) if count <= 2000 else []
            if count > 2000 or len(rows) > 2000:
                sessions = getattr(http.app.state, "db_sessions", None)
                if sessions is None or not getattr(http.app.state, "report_worker_available", False):
                    raise ApiError(503, "report_async_unavailable", "Фоновая выгрузка пока недоступна")
                try:
                    owner_id = UUID(user.id)
                except ValueError as exc:
                    raise ApiError(503, "authentication_unavailable", "Личность не подтверждена") from exc
                async with sessions() as session:
                    job = await ReportJobRepository(session).enqueue(owner_id, request)
                accepted = ReportJobAccepted(job_id=job.id, status=job.status)
                return JSONResponse(status_code=202, content=accepted.model_dump(mode="json"))
            content = await asyncio.to_thread(render_report, request.type, request.format, rows)
            await service.authorize(user, request.type, request.params, fresh=True)
    except TimeoutError as exc:
        raise ApiError(504, "report_timeout", "Превышено время формирования отчёта") from exc
    return _file_response(request, content)


def _file_response(request: ReportExportRequest, content: bytes) -> Response:
    filename = f"{request.type.value}.{request.format.value}"
    return Response(
        content=content,
        media_type=request.format.media_type,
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


@router.get(
    "/jobs/{job_id}",
    operation_id="getReportJob",
    summary="Состояние задания отчёта",
    responses={**_ACCESS_ERRORS, 400: _BAD_REQUEST, 404: _NOT_FOUND, 503: _problem("База данных недоступна")},
)
async def get_report_job(job_id: UUID, user: CurrentUser, session: LksSessionDep) -> ReportJobInfo:
    """Показать владельцу состояние и срок хранения результата."""
    job = await _owned_job(job_id, user.id, session)
    return ReportJobInfo(id=job.id, status=job.status, error_code=job.error_code, expires_at=job.expires_at)


@router.post(
    "/dev/schedules/{schedule_id}/run",
    operation_id="runReportSchedule",
    summary="Вручную запустить расписание отчёта в dev",
    status_code=202,
    responses={
        **_ACCESS_ERRORS,
        400: _BAD_REQUEST,
        404: _problem("Расписание не найдено или маршрут недоступен"),
        422: _UNSUPPORTED_PARAMETERS,
        503: _problem("Источник, проверка доступа или фоновая выгрузка недоступны"),
    },
)
async def run_report_schedule(
    schedule_id: UUID, user: CurrentUser, session: LksSessionDep, service: ReportDataServiceDep, http: Request
) -> ReportJobAccepted:
    """Вручную запустить принадлежащее пользователю расписание в dev."""
    if settings.app_env != "dev":
        raise ApiError(404, "not_found", "Маршрут недоступен")
    try:
        owner_id = UUID(user.id)
    except ValueError as exc:
        raise ApiError(503, "authentication_unavailable", "Личность владельца не подтверждена") from exc
    schedule = await session.scalar(
        select(ReportSchedule).where(ReportSchedule.id == schedule_id, ReportSchedule.owner_id == owner_id)
    )
    if schedule is None:
        raise ApiError(404, "report_schedule_not_found", "Расписание не найдено")
    request = ReportExportRequest.model_validate(schedule.request)
    await service.authorize(user, request.type, request.params)
    sessions = getattr(http.app.state, "db_sessions", None)
    if sessions is None or not getattr(http.app.state, "report_worker_available", False):
        raise ApiError(503, "report_async_unavailable", "Фоновая выгрузка пока недоступна")
    async with sessions() as job_session:
        job = await ReportJobRepository(job_session).enqueue(owner_id, request)
    return ReportJobAccepted(job_id=job.id, status=job.status)


@router.post(
    "/dev/schedules",
    operation_id="createReportSchedule",
    summary="Создать расписание отчёта в dev",
    status_code=201,
    responses={
        **_ACCESS_ERRORS,
        400: _BAD_REQUEST,
        404: _problem("Маршрут недоступен"),
        422: _UNSUPPORTED_PARAMETERS,
        503: _problem("Источник, база данных или проверка доступа недоступны"),
    },
)
async def create_report_schedule(
    body: ReportScheduleCreate, user: CurrentUser, session: LksSessionDep, service: ReportDataServiceDep
) -> ReportScheduleCreated:
    """Сохранить расписание владельца для ручного запуска в dev."""
    if settings.app_env != "dev":
        raise ApiError(404, "not_found", "Маршрут недоступен")
    try:
        owner_id = UUID(user.id)
    except ValueError as exc:
        raise ApiError(503, "authentication_unavailable", "Личность владельца не подтверждена") from exc
    await service.authorize(user, body.request.type, body.request.params)
    schedule = ReportSchedule(
        id=uuid4(),
        owner_id=owner_id,
        cron_expression=body.cron_expression,
        request=body.request.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    session.add(schedule)
    await session.commit()
    return ReportScheduleCreated(id=schedule.id)


@router.get(
    "/jobs/{job_id}/download",
    operation_id="downloadReportJob",
    summary="Скачать готовый отчёт",
    response_class=Response,
    responses={
        **_ACCESS_ERRORS,
        200: _BINARY_RESPONSE,
        400: _BAD_REQUEST,
        404: _NOT_FOUND,
        409: _problem("Отчёт ещё не готов"),
        410: _problem("Срок хранения отчёта истёк"),
        422: _UNSUPPORTED_PARAMETERS,
        503: _problem("Хранилище, источник или проверка доступа недоступны"),
    },
)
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
    await service.authorize(user, parameters.type, parameters.params, fresh=True)
    files = getattr(request.app.state, "statement_files", None)
    if files is None:
        raise ApiError(503, "report_files_unavailable", "Хранилище отчётов не настроено")
    content = await files.get(job.file_key)
    return _file_response(parameters, content)
