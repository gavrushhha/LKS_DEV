"""Полные справочники из локальной копии Т2 с исходными идентификаторами."""

import asyncio

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.schedule_dictionary import ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.schemas.dictionaries import DictionaryItem, DictionaryKind
from app.services.dictionary_read import DictionaryKind as LocalDictionaryKind
from app.services.dictionary_read import DictionaryRecord, read_dictionary_page

logger = get_logger(__name__)
_KINDS: dict[DictionaryKind, LocalDictionaryKind] = {
    "groups": "group",
    "teachers": "teacher",
    "rooms": "room",
}
_MODELS = {"groups": ScheduleGroup, "teachers": ScheduleTeacher, "rooms": ScheduleRoom}


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _item(record: DictionaryRecord) -> DictionaryItem:
    if not record.source_id.isascii() or not record.source_id.isdecimal():
        raise ValueError("ID записи Т2 должен быть положительным bigint")
    extra: dict[str, object]
    if isinstance(record, ScheduleGroup):
        name = _text(record.title) or _text(record.short_title)
        extra = {"short_title": record.short_title, "archived": record.archived}
    elif isinstance(record, ScheduleTeacher):
        name = " ".join(
            part
            for value in (record.last_name, record.first_name, record.middle_name)
            if (part := _text(value))
        )
        extra = {
            "role_guid": record.role_guid,
            "removal_date": record.removal_date.isoformat() if record.removal_date else None,
        }
    elif isinstance(record, ScheduleRoom):
        name = _text(record.title) or _text(record.number)
        extra = {"number": record.number, "building_id": record.building_source_id}
    else:
        raise ValueError("Запись не соответствует справочникам Т5.1")
    if not name:
        raise ValueError("У записи справочника отсутствует название")
    # Подтверждённого общего поля code в трёх таблицах Т2 нет: не выдумываем его.
    return DictionaryItem(id=record.source_id, name=name, source_system="tandem", extra=extra)


class LksDictionarySource:
    """Чтение всех страниц справочника в одной сессии локальной БД ЛКС."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        timeout_seconds: float = 10.0,
        max_records: int = 100_000,
    ) -> None:
        """Принять общий пул с согласованной схемой и ограничениями чтения."""
        self._sessions = sessions
        self._timeout_seconds = timeout_seconds
        self._max_records = max_records

    async def fetch(self, kind: DictionaryKind) -> list[DictionaryItem]:
        """Прочитать полный справочник без записи в БД и без подмены заглушками."""
        try:
            async with asyncio.timeout(self._timeout_seconds):
                async with self._sessions() as session:
                    items: list[DictionaryItem] = []
                    seen: set[str] = set()
                    cursor = None
                    while True:
                        rows, next_cursor = await read_dictionary_page(
                            session, _KINDS[kind], after_id=cursor, limit=200
                        )
                        for row in rows:
                            if not isinstance(row, _MODELS[kind]):
                                raise ValueError("Запись другого справочника")
                            item = _item(row)
                            if item.id in seen:
                                raise ValueError("Источник вернул повторяющийся ID")
                            seen.add(item.id)
                            items.append(item)
                        if len(items) > self._max_records:
                            raise ValueError("Справочник превышает допустимый размер")
                        if next_cursor is None:
                            return items
                        if (
                            not rows
                            or next_cursor != rows[-1].source_id
                            or (cursor is not None and int(next_cursor) <= int(cursor))
                        ):
                            raise ValueError("Источник вернул некорректный курсор")
                        cursor = next_cursor
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("dictionary_source_unavailable", dictionary=kind, error_type=type(exc).__name__)
            raise ApiError(503, "dictionary_source_unavailable", "Источник справочников недоступен") from exc
        except (ValueError, KeyError) as exc:
            logger.warning("dictionary_source_data_invalid", dictionary=kind, error_type=type(exc).__name__)
            raise ApiError(503, "dictionary_data_invalid", "Некорректные данные справочника") from exc
