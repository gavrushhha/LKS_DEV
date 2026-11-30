"""Зависимости чтения шкал оценивания из БД ЛКС."""

from typing import Annotated

from fastapi import Depends

from app.core.config import settings
from app.core.lks_db import LksSessionDep
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.services.grading_scale_service import GradingScaleService


async def get_grading_scale_service(session: LksSessionDep) -> GradingScaleService:
    """Собрать сервис шкал через общий пул БД ЛКС."""
    return GradingScaleService(
        GradingScaleRepository(session, timeout_seconds=settings.dictionary_source_timeout_seconds)
    )


GradingScaleServiceDep = Annotated[GradingScaleService, Depends(get_grading_scale_service)]
