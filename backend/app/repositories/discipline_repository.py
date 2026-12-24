"""Поиск дисциплин в локальной копии."""

import asyncio

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.schedule_dictionary import DICTIONARY_CODE_WHITESPACE, ScheduleDiscipline
from app.repositories.dictionary_read import read_dictionary_records
from app.schemas.dictionaries import DictionaryItem, DictionaryResult, DictionarySearch

logger = get_logger(__name__)


def _code(record: ScheduleDiscipline) -> str | None:
    """Выбрать заполненный код Т2 без создания искусственных значений."""
    for value in (record.user_code, record.number):
        if value and (cleaned := value.strip(DICTIONARY_CODE_WHITESPACE)):
            return cleaned
    return None


class DisciplineRepository:
    """Поиск по коду и названию в SQL с ограничением выдачи."""

    def __init__(self, session: AsyncSession, *, timeout_seconds: float = 10.0) -> None:
        """Принять read-only сессию общего пула Т2 и таймаут чтения."""
        self._session = session
        self._timeout_seconds = timeout_seconds

    async def search(self, search: DictionarySearch) -> DictionaryResult[DictionaryItem]:
        """Получить совпадения по названию и отображаемому коду."""
        try:
            async with asyncio.timeout(self._timeout_seconds):
                records = await read_dictionary_records(self._session, "discipline", search)
                items = []
                for record in records[: search.limit]:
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
                return DictionaryResult(items=items, truncated=len(records) > search.limit)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("discipline_source_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Источник дисциплин недоступен") from exc
        except (ValidationError, ValueError) as exc:
            logger.warning("discipline_source_data_invalid", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Некорректные данные дисциплины") from exc
