"""Схемы API журнала."""

import json
from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, computed_field
from pydantic.json_schema import SkipJsonSchema

from app.schemas.common import PageMeta, Ref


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


class LessonFields(BaseModel):
    id: UUID
    offering_id: UUID
    schedule_entry_external_id: str | None
    date: date
    pair_number: int
    lesson_type: Literal["lecture", "practice", "lab", "seminar", "exam", "consultation"]
    topic: str | None
    homework: str | None
    extra: bool


class LessonResponse(LessonFields):
    closed: bool

    @computed_field  # type: ignore[prop-decorator]
    @property
    def etag(self) -> str:
        """Сильный ETag текущего представления занятия для If-Match."""
        fields = self.model_dump(mode="json", exclude={"etag"})
        payload = json.dumps(fields, sort_keys=True, separators=(",", ":"))
        return f'"{sha256(payload.encode("utf-8")).hexdigest()}"'
