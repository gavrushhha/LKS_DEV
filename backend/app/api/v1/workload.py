"""Чтение и экспорт нагрузки преподавателя."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.core.errors import problem_docs
from app.core.lks_db import LksSessionDep
from app.core.workload_deps import WorkloadAccessDep
from app.schemas.workload import WorkloadQuery, WorkloadResponse
from app.services.workload import calculate_workload, workload_xlsx

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_HEADERS = {"Cache-Control": "private, no-store"}
router = APIRouter(
    prefix="/workload",
    tags=["Workload"],
    responses=problem_docs(
        {
            400: "Некорректные параметры",
            401: "Требуется аутентификация",
            403: "Недостаточно прав",
            503: "Недоступна проверка прав или согласованный снимок",
        }
    ),
)
_Params = Annotated[WorkloadQuery, Query()]


@router.get(
    "",
    response_model_exclude_unset=True,
    operation_id="getWorkload",
    description=(
        "Только активные назначения самого преподавателя или зоны методиста и администратора. "
        "Нужен workload_read на каждое назначение и группу. Ставки и доплаты возвращаются "
        "только самому преподавателю при наличии workload_pay_read."
    ),
    summary="Получить план, факт и отклонение нагрузки",
)
async def get_workload(
    query: _Params,
    access: WorkloadAccessDep,
    session: LksSessionDep,
    response: Response,
) -> WorkloadResponse:
    """Получить нагрузку за учебный период с исключением повторов в итогах."""
    grant = await access.require(session, query, "read")
    result = await calculate_workload(session, query, grant)
    response.headers.update(_HEADERS)
    return result


@router.get(
    "/export",
    operation_id="exportWorkload",
    description=(
        "Нужен workload_export на каждое активное назначение и группу в разрешённой области. "
        "Листы ставок и доплат добавляются только для самого преподавателя при наличии "
        "workload_pay_export. Права повторно проверяются перед выдачей."
    ),
    summary="Скачать учебную нагрузку в Excel",
    response_class=Response,
    responses={
        200: {
            "description": "Учебная нагрузка в формате XLSX",
            "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
            "content": {_XLSX: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def export_workload(query: _Params, access: WorkloadAccessDep, session: LksSessionDep) -> Response:
    """Выгрузить те же показатели периода и повторно проверить право перед выдачей."""
    grant = await access.require(session, query, "export")
    result = await calculate_workload(session, query, grant)
    document = await asyncio.to_thread(workload_xlsx, result)
    await access.require(session, query, "export", previous=grant)
    return Response(
        document,
        media_type=_XLSX,
        headers={**_HEADERS, "Content-Disposition": 'attachment; filename="workload.xlsx"'},
    )
