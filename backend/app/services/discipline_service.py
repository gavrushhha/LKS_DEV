"""Проверка параметров постраничного поиска дисциплин."""

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.repositories.discipline_repository import DisciplineRepository
from app.schemas.dictionaries import DictionaryPage

logger = get_logger(__name__)


class DisciplineService:
    """Поиск через репозиторий без полной выгрузки справочника в память."""

    def __init__(self, repository: DisciplineRepository) -> None:
        """Принять репозиторий через зависимости приложения."""
        self._repository = repository

    async def list_items(
        self,
        q: str | None = None,
        *,
        limit: int = 50,
        after_id: str | None = None,
    ) -> DictionaryPage:
        """Проверить запрос и передать поиск с пагинацией в БД."""
        if q is not None and (not isinstance(q, str) or len(q) > 200):
            raise ApiError(400, "validation_error", "Длина поисковой строки — до 200 символов")
        if q is not None and "\x00" in q:
            raise ApiError(400, "validation_error", "Поисковая строка содержит недопустимый нулевой символ")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ApiError(400, "validation_error", "Размер страницы должен быть от 1 до 200")
        if after_id is not None and (
            not isinstance(after_id, str)
            or len(after_id) > 19
            or not after_id.isascii()
            or not after_id.isdecimal()
            or after_id.startswith("0")
            or not 0 < int(after_id) < 2**63
        ):
            raise ApiError(400, "validation_error", "Некорректный курсор дисциплин")
        query = q.strip() if q else ""
        result = await self._repository.page(query, after_id=after_id, limit=limit)
        logger.info(
            "discipline_search_completed",
            records=len(result.items),
            has_query=bool(query),
            has_next=result.next_cursor is not None,
        )
        return result
