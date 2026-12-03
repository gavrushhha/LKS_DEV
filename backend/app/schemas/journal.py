"""Схемы запросов и ответов для работы с оценками."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, SkipValidation

from app.schemas.common import Ref

GradeType = Literal["current", "control", "credit", "exam", "coursework"]


class GradeResponse(BaseModel):
    """Оценка в формате контракта журнала."""

    id: UUID
    offering_id: UUID
    lesson_id: UUID | None
    student: Ref
    value: str
    grade_type: GradeType
    weight: float
    comment: str | None
    created_at: datetime
    updated_at: datetime
    etag: str


class GradeBulkItem(BaseModel):
    """Одна запись массового запроса оценок."""

    student_id: UUID
    lesson_id: UUID | None = None
    value: str = Field(max_length=10)
    grade_type: GradeType
    weight: Decimal = Decimal("1.0")
    comment: str | None = Field(default=None, max_length=500)


class GradeBulkRequest(BaseModel):
    """Массовый запрос с ограничением количества записей."""

    items: list[SkipValidation[GradeBulkItem]] = Field(max_length=500)


class GradePatchRequest(BaseModel):
    """Новые значение и комментарий к оценке."""

    value: str = Field(max_length=10)
    comment: str | None = Field(default=None, max_length=500)


class BulkError(BaseModel):
    """Ошибка отдельной записи массового запроса."""

    index: int
    code: str
    message: str


class BulkResult(BaseModel):
    """Результат массовой записи оценок."""

    applied: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[BulkError] = Field(default_factory=list)
