"""Схемы ответа для чтения ведомостей."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models.journal import StatementStatus


class StatementRead(BaseModel):
    """Сохранённая версия ведомости и снимок её строк."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    offering_id: UUID
    period_id: UUID
    version: int
    status: StatementStatus
    rows: list[dict[str, object]]
    formed_at: datetime | None
    closed_at: datetime | None


class StatementList(BaseModel):
    """Страница ведомостей."""

    items: list[StatementRead]
    limit: int
    offset: int
