"""Чтение локальных справочников расписания из БД ЛКС."""

from functools import cache
from typing import Literal, cast

from sqlalchemy import BigInteger, MetaData, Table, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql.selectable import Subquery

from app.models.base import Base
from app.models.schedule_dictionary import (
    DICTIONARY_CODE_WHITESPACE,
    ScheduleDiscipline,
    ScheduleGroup,
    ScheduleRoom,
    ScheduleTeacher,
)

DictionaryKind = Literal["group", "room", "teacher", "discipline"]
DictionaryRecord = ScheduleGroup | ScheduleRoom | ScheduleTeacher | ScheduleDiscipline


@cache
def dictionary_model[Model: Base](model: type[Model], schema: str) -> type[Model]:
    """Выбрать схему отдельного справочника внутри общей сессии ЛКС."""
    if schema == "education":
        return model
    table = cast(Table, model.__table__).to_metadata(MetaData(), schema=schema)
    return aliased(model, table, adapt_on_names=True)


def dictionary_ids_by_guid(
    source_id: InstrumentedAttribute[str], guid: InstrumentedAttribute[str | None]
) -> Subquery:
    """Вернуть по одному локальному ID на GUID для соединения со справочником."""
    guid_key = func.replace(func.lower(guid), "-", "")
    return (
        select(guid_key.label("guid"), func.min(source_id).label("source_id"))
        .where(guid.is_not(None))
        .group_by(guid_key)
        .subquery()
    )


async def read_dictionary_item(
    session: AsyncSession, kind: DictionaryKind, source_id: str
) -> DictionaryRecord | None:
    """Найти запись локального справочника по строковому ID источника."""
    models: dict[str, type[DictionaryRecord]] = {
        "group": ScheduleGroup,
        "room": ScheduleRoom,
        "teacher": ScheduleTeacher,
        "discipline": ScheduleDiscipline,
    }
    if kind not in models:
        raise ValueError("Неизвестный справочник")
    if not isinstance(source_id, str) or not source_id or len(source_id) > 64:
        raise ValueError("Некорректный идентификатор")
    return cast(DictionaryRecord | None, await session.get(models[kind], source_id))


async def read_dictionary_page(
    session: AsyncSession,
    kind: DictionaryKind,
    *,
    after_id: str | None = None,
    limit: int = 100,
    query: str | None = None,
) -> tuple[list[DictionaryRecord], str | None]:
    """Прочитать страницу по строковому ID; курсор равен ID последней записи."""
    models: dict[str, type[DictionaryRecord]] = {
        "group": ScheduleGroup,
        "room": ScheduleRoom,
        "teacher": ScheduleTeacher,
        "discipline": ScheduleDiscipline,
    }
    if kind not in models:
        raise ValueError("Неизвестный справочник")
    if query is not None and (kind != "discipline" or not isinstance(query, str) or len(query) > 200):
        raise ValueError("Поиск доступен для дисциплин, длина строки — до 200 символов")
    if query is not None and "\x00" in query:
        raise ValueError("Поисковая строка содержит недопустимый нулевой символ")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("Размер страницы должен быть от 1 до 200")
    if after_id is not None and (
        not isinstance(after_id, str)
        or not after_id.isascii()
        or not after_id.isdecimal()
        or len(after_id) > 19
        or int(after_id) >= 2**63
    ):
        raise ValueError("Некорректный курсор")
    model = models[kind]
    numeric_id = sql_cast(model.source_id, BigInteger)
    statement = select(model).order_by(numeric_id, model.source_id).limit(limit + 1)
    if query:
        # Код ответа и код в поиске должны совпадать, включая пустой user_code.
        code = func.coalesce(
            func.nullif(func.trim(ScheduleDiscipline.user_code, DICTIONARY_CODE_WHITESPACE), ""),
            func.nullif(func.trim(ScheduleDiscipline.number, DICTIONARY_CODE_WHITESPACE), ""),
        )
        statement = statement.where(
            or_(
                ScheduleDiscipline.title.icontains(query, autoescape=True),
                code.icontains(query, autoescape=True),
            )
        )
    if after_id is not None:
        statement = statement.where(numeric_id > int(after_id))
    rows = cast(list[DictionaryRecord], list((await session.scalars(statement)).all()))
    has_next = len(rows) > limit
    page = rows[:limit]
    return page, page[-1].source_id if has_next else None


async def read_dictionary_records(
    session: AsyncSession,
    kind: Literal["group", "room", "teacher"],
    *,
    max_records: int = 100_000,
) -> list[ScheduleGroup | ScheduleRoom | ScheduleTeacher]:
    """Прочитать весь справочник одним ограниченным запросом для прогрева кэша."""
    models: dict[str, type[ScheduleGroup | ScheduleRoom | ScheduleTeacher]] = {
        "group": ScheduleGroup,
        "room": ScheduleRoom,
        "teacher": ScheduleTeacher,
    }
    if kind not in models:
        raise ValueError("Неизвестный справочник")
    if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
        raise ValueError("Допустимый размер справочника должен быть положительным")
    model = models[kind]
    numeric_id = sql_cast(model.source_id, BigInteger)
    statement = select(model).order_by(numeric_id, model.source_id).limit(max_records + 1)
    return cast(
        list[ScheduleGroup | ScheduleRoom | ScheduleTeacher],
        list((await session.scalars(statement)).all()),
    )
