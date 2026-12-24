"""Чтение локальных справочников расписания из БД ЛКС."""

from functools import cache
from typing import Any, Literal, cast

from sqlalchemy import BigInteger, MetaData, String, Table, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql import ColumnElement, SQLColumnExpression
from sqlalchemy.sql.selectable import Subquery

from app.models.base import Base
from app.models.schedule_dictionary import (
    DICTIONARY_CODE_WHITESPACE,
    ScheduleDiscipline,
    ScheduleGroup,
    ScheduleRoom,
    ScheduleTeacher,
)
from app.schemas.dictionaries import DictionarySearch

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


def discipline_code() -> ColumnElement[str]:
    """Выбрать первый непустой код дисциплины так же, как при формировании ответа."""
    return func.coalesce(
        func.nullif(func.trim(ScheduleDiscipline.user_code, DICTIONARY_CODE_WHITESPACE), ""),
        func.nullif(func.trim(ScheduleDiscipline.number, DICTIONARY_CODE_WHITESPACE), ""),
        type_=String,
    )


def _name_part(column: InstrumentedAttribute[str | None]) -> ColumnElement[str]:
    part = func.nullif(func.trim(column, DICTIONARY_CODE_WHITESPACE), "", type_=String)
    return func.coalesce(part + " ", "")


async def read_dictionary_records(
    session: AsyncSession,
    kind: DictionaryKind,
    search: DictionarySearch,
) -> list[DictionaryRecord]:
    """Выбрать совпадения в числовом порядке ID и одну строку для признака усечения."""
    models: dict[str, type[DictionaryRecord]] = {
        "group": ScheduleGroup,
        "room": ScheduleRoom,
        "teacher": ScheduleTeacher,
        "discipline": ScheduleDiscipline,
    }
    fields: tuple[SQLColumnExpression[Any], ...]
    if kind == "group":
        fields = (ScheduleGroup.title, ScheduleGroup.short_title)
    elif kind == "room":
        fields = (ScheduleRoom.title, ScheduleRoom.number)
    elif kind == "teacher":
        # Пробел добавляется только после непустой части отображаемого ФИО.
        name = func.trim(
            _name_part(ScheduleTeacher.last_name)
            + _name_part(ScheduleTeacher.first_name)
            + _name_part(ScheduleTeacher.middle_name)
        )
        fields = (name,)
    elif kind == "discipline":
        fields = (ScheduleDiscipline.title, discipline_code())
    else:
        raise ValueError("Неизвестный справочник")
    model = models[kind]
    statement = (
        select(model)
        .where(or_(*(field.icontains(search.q, autoescape=True) for field in fields)))
        .order_by(sql_cast(model.source_id, BigInteger), model.source_id)
        .limit(search.limit + 1)
    )
    return cast(list[DictionaryRecord], list((await session.scalars(statement)).all()))
