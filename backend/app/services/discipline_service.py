"""Поиск дисциплин по подстроке."""

from app.core.logging import get_logger
from app.repositories.discipline_repository import DisciplineRepository
from app.schemas.dictionaries import DictionaryItem, DictionaryResult, DictionarySearch

logger = get_logger(__name__)


class DisciplineService:
    """Поиск через репозиторий без полной выгрузки справочника в память."""

    def __init__(self, repository: DisciplineRepository) -> None:
        """Принять репозиторий через зависимости приложения."""
        self._repository = repository

    async def list_items(self, search: DictionarySearch) -> DictionaryResult[DictionaryItem]:
        """Выполнить поиск без записи текста запроса и результатов в журнал."""
        result = await self._repository.search(search)
        logger.info("discipline_search_completed")
        return result
