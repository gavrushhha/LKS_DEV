"""Постраничный поиск дисциплин в локальной копии Т2."""

import asyncio

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.schedule_dictionary import DICTIONARY_CODE_WHITESPACE, ScheduleDiscipline
from app.repositories.dictionary_read import read_dictionary_page
from app.schemas.dictionaries import DictionaryItem, DictionaryPage

logger = get_logger(__name__)


def _code(record: ScheduleDiscipline) -> str | None:
    """Выбрать заполненный код Т2 без создания искусственных значений."""
    for value in (record.user_code, record.number):
        if value and (cleaned := value.strip(DICTIONARY_CODE_WHITESPACE)):
            return cleaned
    return None


class DisciplineRepository:
    """Поиск по коду и названию в SQL с ограничением размера страницы."""

    def __init__(self, session: AsyncSession, *, timeout_seconds: float = 10.0) -> None:
        """Принять read-only сессию общего пула Т2 и таймаут чтения."""
        self._session = session
        self._timeout_seconds = timeout_seconds

    async def page(self, query: str, *, after_id: str | None, limit: int) -> DictionaryPage:
        """Получить только подходящие записи текущей страницы из БД."""
        try:
            async with asyncio.timeout(self._timeout_seconds):
                records, cursor = await read_dictionary_page(
                    self._session, "discipline", after_id=after_id, limit=limit, query=query or None
                )
                items = []
                for record in records:
                    if (
                        not isinstance(record, ScheduleDiscipline)
                        or not record.title
                        or not record.title.strip()
                    ):
                        raise ValueError("У дисциплины отсутствует название")
                    items.append(
                        DictionaryItem(
                            id=record.source_id,
                            name=record.title.strip(),
                            code=_code(record),
                            source_system="tandem",
                        )
                    )
                return DictionaryPage(items=items, next_cursor=cursor)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("discipline_source_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Источник дисциплин недоступен") from exc
        except (ValidationError, ValueError) as exc:
            logger.warning("discipline_source_data_invalid", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Некорректные данные дисциплины") from exc
