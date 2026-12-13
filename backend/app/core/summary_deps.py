"""Зависимости авторизованной сводки и заменяемого расчёта."""

from typing import Annotated

from fastapi import Depends

from app.core.access_deps import AccessClientDep
from app.core.lks_db import LksSessionDep
from app.repositories.journal_summary import JournalSummaryRepository
from app.services.brs_calculation import TandemSummaryCalculation
from app.services.journal_read_access import JournalReadAccess
from app.services.journal_summary import (
    JournalSummaryService,
    SummaryCalculationProvider,
)


def get_summary_calculation() -> SummaryCalculationProvider:
    """Предоставить штатный расчёт двух поддерживаемых вариантов Тандема."""
    return TandemSummaryCalculation()


async def get_summary_service(
    session: LksSessionDep,
    access: AccessClientDep,
    calculation: Annotated[SummaryCalculationProvider, Depends(get_summary_calculation)],
) -> JournalSummaryService:
    """Собрать проекцию с общими БД, авторизацией и расчётным провайдером."""
    return JournalSummaryService(
        JournalSummaryRepository(session), JournalReadAccess(session, access), calculation
    )


JournalSummaryServiceDep = Annotated[JournalSummaryService, Depends(get_summary_service)]
