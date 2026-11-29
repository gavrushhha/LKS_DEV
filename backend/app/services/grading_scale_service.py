"""Получение проверенных шкал оценивания из репозитория."""

from app.core.logging import get_logger
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.schemas.dictionaries import GradingScale

logger = get_logger(__name__)


class GradingScaleService:
    """Сервис чтения шкал, независимый от HTTP и способа подключения к БД."""

    def __init__(self, repository: GradingScaleRepository) -> None:
        """Принять репозиторий через зависимости приложения."""
        self._repository = repository

    async def list_scales(self) -> list[GradingScale]:
        """Получить шкалы и записать количество без содержимого записей."""
        scales = await self._repository.list_all()
        logger.info("grading_scales_read", records=len(scales))
        return scales
