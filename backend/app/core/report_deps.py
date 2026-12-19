"""Зависимость сборки отчётов из предметных сервисов."""

from typing import Annotated

from fastapi import Depends

from app.core.summary_deps import JournalSummaryServiceDep
from app.domain.report_types import ReportType
from app.services.report_data import ReportDataService, SummaryReportAdapter


def get_report_data_service(summary: JournalSummaryServiceDep) -> ReportDataService:
    """Подключить доступные адаптеры к авторизованной сводке."""
    return ReportDataService(
        {
            ReportType.GRADES: SummaryReportAdapter(summary, ReportType.GRADES),
            ReportType.ATTENDANCE: SummaryReportAdapter(summary, ReportType.ATTENDANCE),
        }
    )


ReportDataServiceDep = Annotated[ReportDataService, Depends(get_report_data_service)]
