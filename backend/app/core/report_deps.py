"""Зависимость сборки отчётов из предметных сервисов."""

from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.lks_db import LksSessionDep
from app.core.summary_deps import JournalSummaryServiceDep
from app.domain.report_types import ReportType
from app.integrations.access import AccessClient
from app.services.journal_read_access import JournalReadAccess
from app.services.report_data import ReportDataAdapter, ReportDataService, SummaryReportAdapter
from app.services.report_workload import WorkloadReportAdapter
from app.source.tandem.client import TandemClient
from app.source.tandem.workload import TandemWorkloadReader


def workload_configured(app: Starlette) -> bool:
    """Проверить явное включение отчёта и наличие источника нагрузки."""
    return bool(
        settings.report_workload_enabled
        and settings.tandem_db_dsn.get_secret_value()
        and getattr(app.state, "tandem_client", None)
    )


def build_workload_adapter(
    app: Starlette, session: AsyncSession, access: AccessClient
) -> WorkloadReportAdapter | None:
    """Собрать адаптер нагрузки с общим клиентом источника."""
    if not workload_configured(app):
        return None
    client = cast(TandemClient, app.state.tandem_client)
    return WorkloadReportAdapter(session, JournalReadAccess(session, access), TandemWorkloadReader(client))


def get_workload_adapter(
    request: Request, session: LksSessionDep, access: AccessClientDep
) -> WorkloadReportAdapter | None:
    """Подключить штатный адаптер нагрузки для HTTP."""
    return build_workload_adapter(request.app, session, access)


def get_report_data_service(
    summary: JournalSummaryServiceDep,
    workload: Annotated[WorkloadReportAdapter | None, Depends(get_workload_adapter)] = None,
) -> ReportDataService:
    """Подключить доступные адаптеры сводки и нагрузки."""
    adapters: dict[ReportType, ReportDataAdapter] = {
        ReportType.GRADES: SummaryReportAdapter(summary, ReportType.GRADES),
        ReportType.ATTENDANCE: SummaryReportAdapter(summary, ReportType.ATTENDANCE),
    }
    if workload is not None:
        adapters[ReportType.WORKLOAD] = workload
    return ReportDataService(adapters)


ReportDataServiceDep = Annotated[ReportDataService, Depends(get_report_data_service)]
