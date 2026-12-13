"""Зависимости чтения шкал оценивания из БД ЛКС."""

from typing import Annotated

from fastapi import Depends

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.lks_db import LksSessionDep
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.services.grading_scale_service import GradingScaleService
from app.services.journal_read_access import JournalReadAccess
from app.services.resource_grading_scales import ResourceGradingScaleService


async def get_grading_scale_service(session: LksSessionDep) -> GradingScaleService:
    """Собрать сервис шкал через общий пул БД ЛКС."""
    return GradingScaleService(
        GradingScaleRepository(session, timeout_seconds=settings.dictionary_source_timeout_seconds)
    )


GradingScaleServiceDep = Annotated[GradingScaleService, Depends(get_grading_scale_service)]


async def get_resource_grading_scale_service(
    session: LksSessionDep, access: AccessClientDep
) -> ResourceGradingScaleService:
    """Собрать ресурсное чтение без изменения зависимостей каталога и записи."""
    return ResourceGradingScaleService(
        GradingScaleRepository(session, timeout_seconds=settings.dictionary_source_timeout_seconds),
        JournalReadAccess(session, access),
        access,
    )


ResourceGradingScaleServiceDep = Annotated[
    ResourceGradingScaleService, Depends(get_resource_grading_scale_service)
]
