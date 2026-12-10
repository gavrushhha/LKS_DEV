"""Контракт записей и фильтров истории журнала."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Ref
from app.schemas.journal import LessonDate

HistoryEntity = Literal["lesson", "grade", "attendance"]
HistoryAction = Literal["create", "update", "delete"]


class AuditRecord(BaseModel):
    """Публичная запись истории без изменения сохранённого аудита."""

    id: UUID
    entity: HistoryEntity
    entity_id: UUID
    action: HistoryAction
    actor: Ref
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    created_at: datetime


class HistoryFilters(BaseModel):
    """Фильтры истории и границы страницы."""

    model_config = ConfigDict(extra="forbid")
    entity: HistoryEntity | None = Field(default=None, description="Вид изменённой сущности журнала")
    action: HistoryAction | None = Field(default=None, description="Создание, изменение или удаление")
    actor_id: UUID | None = Field(default=None, description="UUID автора изменения")
    student_id: UUID | None = Field(default=None, description="UUID студента для оценок и посещаемости")
    date_from: LessonDate | None = Field(
        default=None, description="Первая дата изменения в UTC, включительно"
    )
    date_to: LessonDate | None = Field(
        default=None, description="Последняя дата изменения в UTC, включительно"
    )
    limit: int = Field(default=50, ge=1, le=200, description="Количество записей на странице")
    cursor: str | None = Field(
        default=None,
        min_length=1,
        max_length=768,
        description="Курсор из X-Next-Cursor предыдущей страницы с теми же фильтрами",
    )
