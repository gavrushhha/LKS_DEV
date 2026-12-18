"""Сборка данных отчётов из разрешённых предметных сервисов."""

from collections.abc import Mapping
from typing import Protocol
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.report_types import ReportType
from app.schemas.reports import ReportParameters
from app.schemas.summary import JournalSummary


class SummaryReader(Protocol):
    """Авторизованное чтение рассчитанной сводки дисциплины."""

    async def read(self, user: User, offering_id: UUID, student_id: UUID | None = None) -> JournalSummary:
        """Получить сводку в пределах доступа пользователя."""
        ...


class ReportDataAdapter(Protocol):
    """Источник строк отчёта заданного вида."""

    async def read(self, user: User, params: ReportParameters) -> list[dict[str, object]]:
        """Получить разрешённые строки отчёта."""
        ...


class WorkloadReader(Protocol):
    """Авторизованное чтение данных учебной нагрузки."""

    async def read(self, user: User, params: ReportParameters) -> list[dict[str, object]]:
        """Получить показатели нагрузки в разрешённой области."""
        ...


class WorkloadReportAdapter:
    """Передача нагрузки из предметного сервиса без дополнительного расчёта."""

    def __init__(self, source: WorkloadReader) -> None:
        """Принять авторизованный источник нагрузки."""
        self._source = source

    async def read(self, user: User, params: ReportParameters) -> list[dict[str, object]]:
        """Получить строки нагрузки с исходными параметрами."""
        return await self._source.read(user, params)


class SummaryReportAdapter:
    """Адаптер оценок или посещаемости к существующей сводке."""

    def __init__(self, summary: SummaryReader, report_type: ReportType) -> None:
        """Принять сервис сводки и нужный вид проекции."""
        if report_type not in (ReportType.GRADES, ReportType.ATTENDANCE):
            raise ValueError("Неподдерживаемый вид сводки")
        self._summary = summary
        self._type = report_type

    async def read(self, user: User, params: ReportParameters) -> list[dict[str, object]]:
        """Передать доступ сервису сводки и выбрать поля без пересчёта."""
        if params.date_from is not None or params.date_to is not None:
            raise ApiError(422, "report_period_unsupported", "Фильтрация сводки по датам не поддерживается")
        summary = await self._summary.read(user, params.offering_id)
        if summary.offering_id != params.offering_id:
            raise ApiError(503, "report_source_mismatch", "Сводка относится к другой дисциплине")
        if self._type == ReportType.GRADES:
            return [
                {"student": row.student.name, "avg": row.avg, "brs_points": row.brs_points}
                for row in summary.students
            ]
        return [
            {"student": row.student.name, "absences": row.absences, "lates": row.lates}
            for row in summary.students
        ]


class ReportDataService:
    """Выбор адаптера и проверка роли для сборки отчёта."""

    def __init__(self, adapters: Mapping[ReportType, ReportDataAdapter]) -> None:
        """Принять адаптеры подключённых источников."""
        self._adapters = dict(adapters)

    async def build(
        self, user: User, report_type: ReportType, params: ReportParameters
    ) -> list[dict[str, object]]:
        """Собрать строки через предметный сервис без локального расчёта."""
        if not set(user.roles) & {"teacher", "methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет прав на создание отчёта")
        adapter = self._adapters.get(report_type)
        if adapter is None:
            raise ApiError(503, "report_source_unavailable", "Источник данных отчёта не подключён")
        return await adapter.read(user, params)
