"""Авторизованная выгрузка учебной нагрузки выбранной дисциплины."""

from decimal import Decimal

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.journal import Offering
from app.schemas.reports import ReportParameters
from app.services.journal_read_access import JournalReadAccess
from app.source.tandem.workload import TandemWorkloadReader

logger = get_logger(__name__)


class WorkloadReportAdapter:
    """Связь авторизованной реализации с учебными часами Тандема."""

    def __init__(
        self, session: AsyncSession, access: JournalReadAccess, reader: TandemWorkloadReader
    ) -> None:
        """Принять локальную сессию, проверку области и источник нагрузки."""
        self._session = session
        self._access = access
        self._reader = reader

    async def _authorized_offering(
        self, user: User, params: ReportParameters, *, fresh: bool = False
    ) -> Offering:
        if params.date_from is not None or params.date_to is not None:
            raise ApiError(
                422, "report_period_unsupported", "Нагрузка выгружается за учебный период дисциплины"
            )
        scope = await self._access.authorize(user, params.offering_id, fresh=fresh)
        offering = await self._session.scalar(
            select(Offering)
            .where(Offering.id == params.offering_id, scope.offering_predicate())
            .execution_options(populate_existing=True)
        )
        if offering is None:
            raise ApiError(403, "insufficient_scope", "Нет доступа к нагрузке дисциплины")
        return offering

    async def authorize(self, user: User, params: ReportParameters, *, fresh: bool = False) -> None:
        """Проверить параметры и область нагрузки без чтения часов."""
        await self._authorized_offering(user, params, fresh=fresh)

    async def estimate(self, user: User, params: ReportParameters) -> int:
        """Подтвердить допустимость выгрузки с одной строкой результата."""
        await self.authorize(user, params)
        return 1

    async def read(self, user: User, params: ReportParameters) -> list[dict[str, object]]:
        """Получить план и факт для преподавателя, назначенного на дисциплину."""
        offering = await self._authorized_offering(user, params)
        try:
            group_number = int(offering.group_id)
        except ValueError as exc:
            raise ApiError(
                503, "report_workload_unmapped", "Группа не связана с источником нагрузки"
            ) from exc
        if str(group_number) != offering.group_id or not 0 < group_number <= 2**63 - 1:
            raise ApiError(503, "report_workload_unmapped", "Группа не связана с источником нагрузки")
        try:
            amounts = await self._reader.read(
                offering.teacher_id, offering.curriculum_unit_id, offering.period_id, group_number
            )
        except (OSError, TimeoutError, ValueError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            logger.warning("workload_source_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "report_source_unavailable", "Источник учебной нагрузки недоступен") from exc
        return [
            {"planned_hours": Decimal(amounts.planned) / 100, "actual_hours": Decimal(amounts.actual) / 100}
        ]
