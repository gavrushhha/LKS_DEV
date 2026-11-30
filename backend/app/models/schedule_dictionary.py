"""Локальные справочники расписания; идентификаторы сохраняются как строки."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# Одинаковое удаление пробельных символов Unicode в SQL, индексе и JSON-ответе (как str.strip).
DICTIONARY_CODE_WHITESPACE = (
    " \t\n\r\f\v\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
_DISCIPLINE_CODE_EXPR = func.coalesce(
    func.nullif(func.trim(text("user_code"), DICTIONARY_CODE_WHITESPACE), ""),
    func.nullif(func.trim(text("number"), DICTIONARY_CODE_WHITESPACE), ""),
).label("code_expr")


class ScheduleGroup(Base):
    """Академическая группа, полученная из источника."""

    __tablename__ = "schedule_group"
    __table_args__ = (Index("ix_schedule_group_numeric_id", text("CAST(source_id AS BIGINT)"), "source_id"),)
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str | None] = mapped_column(Text)
    short_title: Mapped[str | None] = mapped_column(Text)
    archived: Mapped[bool | None] = mapped_column(Boolean)


class ScheduleRoom(Base):
    """Помещение и идентификатор здания из источника."""

    __tablename__ = "schedule_room"
    __table_args__ = (Index("ix_schedule_room_numeric_id", text("CAST(source_id AS BIGINT)"), "source_id"),)
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    number: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    building_source_id: Mapped[str | None] = mapped_column(String(64))


class ScheduleTeacher(Base):
    """Роль преподавателя и подтверждённые поля человека."""

    __tablename__ = "schedule_teacher"
    __table_args__ = (
        Index("ix_schedule_teacher_numeric_id", text("CAST(source_id AS BIGINT)"), "source_id"),
    )
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role_guid: Mapped[str | None] = mapped_column(String(64))
    last_name: Mapped[str | None] = mapped_column(Text)
    first_name: Mapped[str | None] = mapped_column(Text)
    middle_name: Mapped[str | None] = mapped_column(Text)
    removal_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))


class ScheduleDiscipline(Base):
    """Дисциплина реестра, связанная с таблицей дисциплин источника."""

    __tablename__ = "schedule_discipline"
    __table_args__ = (
        Index("ix_schedule_discipline_numeric_id", text("CAST(source_id AS BIGINT)"), "source_id"),
        Index(
            "ix_schedule_discipline_title_trgm",
            "title",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        ),
        Index(
            "ix_schedule_discipline_code_trgm",
            _DISCIPLINE_CODE_EXPR,
            postgresql_using="gin",
            postgresql_ops={"code_expr": "gin_trgm_ops"},
        ),
    )
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str | None] = mapped_column(Text)
    number: Mapped[str | None] = mapped_column(Text)
    user_code: Mapped[str | None] = mapped_column(Text)
    source_guid: Mapped[str | None] = mapped_column(String(64))
