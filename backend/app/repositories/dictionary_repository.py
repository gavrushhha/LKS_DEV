"""Получение справочников независимо от конкретного источника."""

from typing import Protocol

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.schemas.dictionaries import DictionaryItem, DictionaryKind, DictionaryResult, DictionarySearch

logger = get_logger(__name__)


class DictionarySource(Protocol):
    """Контракт источника поиска по справочнику."""

    async def fetch(self, kind: DictionaryKind, search: DictionarySearch) -> DictionaryResult[DictionaryItem]:
        """Прочитать и преобразовать совпадения."""
        ...


class DictionaryRepository:
    """Доступ к справочникам независимо от способа хранения."""

    def __init__(self, source: DictionarySource) -> None:
        """Принять готовый источник через зависимости приложения."""
        self._source = source

    async def list_items(
        self, kind: DictionaryKind, search: DictionarySearch
    ) -> DictionaryResult[DictionaryItem]:
        """Получить результаты поиска из выбранного источника и преобразовать ошибки БД/данных."""
        try:
            return await self._source.fetch(kind, search)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("dictionary_source_unavailable", dictionary=kind, error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Источник справочников недоступен") from exc
        except (ValidationError, ValueError, KeyError) as exc:
            logger.warning("dictionary_source_data_invalid", dictionary=kind, error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Некорректные данные справочника") from exc
