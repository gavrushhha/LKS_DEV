"""Сборка данных отчётов из разрешённых предметных сервисов."""

from collections.abc import Mapping
from dataclasses import replace
from typing import Protocol
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.report_types import ReportType
from app.schemas.reports import ReportParameters
from app.schemas.summary import JournalSummary

REPORT_ROLES = ("teacher", "methodist", "admin")


def _report_user(user: User) -> User:
    roles = tuple(role for role in user.roles if role in REPORT_ROLES)
    if not roles:
        raise ApiError(403, "insufficient_scope", "Нет прав на экспорт отчёта")
    return replace(user, roles=roles)


def _validate_summary_params(params: ReportParameters) -> None:
    if params.date_from is not None or params.date_to is not None:
        raise ApiError(422, "report_period_unsupported", "Фильтрация сводки по датам не поддерживается")


class SummaryReader(Protocol):
    """Авторизованное чтение рассчитанной сводки дисциплины."""

    async def read(self, user: User, offering_id: UUID, student_id: UUID | None = None) -> JournalSummary:
        """Получить сводку в пределах доступа пользователя."""
        ...

    async def count_students(self, user: User, offering_id: UUID) -> int:
        """Подсчитать разрешённые строки без расчёта сводки."""
        ...

    async def authorize(self, user: User, offering_id: UUID, *, fresh: bool = False) -> None:
        """Проверить доступ без чтения сводки."""
        ...


class ReportDataAdapter(Protocol):
    """Источник строк отчёта заданного вида."""

    async def read(self, user: User, params: ReportParameters) -> list[dict[str, object]]:
        """Получить разрешённые строки отчёта."""
        ...

    async def estimate(self, user: User, params: ReportParameters) -> int:
        """Подсчитать строки доступной выгрузки."""
        ...

    async def authorize(self, user: User, params: ReportParameters, *, fresh: bool = False) -> None:
        """Проверить параметры и обязательные ресурсные права."""
        ...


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
        _validate_summary_params(params)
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

    async def estimate(self, user: User, params: ReportParameters) -> int:
        """Подсчитать доступных студентов до загрузки сводки."""
        _validate_summary_params(params)
        return await self._summary.count_students(user, params.offering_id)

    async def authorize(self, user: User, params: ReportParameters, *, fresh: bool = False) -> None:
        """Проверить параметры и доступ к источнику без расчёта."""
        _validate_summary_params(params)
        await self._summary.authorize(user, params.offering_id, fresh=fresh)


class ReportDataService:
    """Выбор адаптера и проверка роли для сборки отчёта."""

    def __init__(self, adapters: Mapping[ReportType, ReportDataAdapter]) -> None:
        """Принять адаптеры подключённых источников."""
        self._adapters = dict(adapters)

    def _adapter(self, report_type: ReportType) -> ReportDataAdapter:
        adapter = self._adapters.get(report_type)
        if adapter is None:
            raise ApiError(503, "report_source_unavailable", "Источник данных отчёта не подключён")
        return adapter

    async def build(
        self, user: User, report_type: ReportType, params: ReportParameters
    ) -> list[dict[str, object]]:
        """Собрать строки через предметный сервис без локального расчёта."""
        user = _report_user(user)
        return await self._adapter(report_type).read(user, params)

    async def estimate(self, user: User, report_type: ReportType, params: ReportParameters) -> int:
        """Оценить число строк до сборки данных по авторизованной области."""
        user = _report_user(user)
        return await self._adapter(report_type).estimate(user, params)

    async def authorize(
        self, user: User, report_type: ReportType, params: ReportParameters, *, fresh: bool = False
    ) -> None:
        """Проверить допустимость запроса и область доступа без сборки отчёта."""
        user = _report_user(user)
        await self._adapter(report_type).authorize(user, params, fresh=fresh)
