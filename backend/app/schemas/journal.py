"""Схемы API журнала."""

from uuid import UUID

from pydantic import BaseModel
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
