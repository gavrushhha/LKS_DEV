"""Схемы API журнала."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from pydantic.json_schema import SkipJsonSchema

from app.schemas.common import PageMeta, Ref

LessonType = Literal["lecture", "practice", "lab", "seminar", "exam", "consultation"]


class OfferingResponse(BaseModel):
    """Дисциплина преподавателя для группы в учебном периоде."""

    id: UUID
    discipline: Ref
    group: Ref
    teacher: Ref
    period: Ref
    grading_scale_id: UUID | SkipJsonSchema[None] = None


class OfferingList(BaseModel):
    """Доступные дисциплины журнала и метаданные списка."""

    items: list[OfferingResponse]
    meta: PageMeta


class LessonResponse(BaseModel):
    """Занятие журнала с признаком закрытия и ETag текущего представления."""

    id: UUID
    offering_id: UUID
    schedule_entry_external_id: str | None
    date: date
    pair_number: int
    lesson_type: LessonType
    topic: str | None
    homework: str | None
    extra: bool
    closed: bool
    etag: str
