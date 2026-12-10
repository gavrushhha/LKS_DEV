"""Схемы API журнала."""

import json
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    SkipValidation,
    StrictBool,
    computed_field,
    field_validator,
)
from pydantic.json_schema import SkipJsonSchema, WithJsonSchema

from app.schemas.common import PageMeta, Ref


def _parse_lesson_date(value: object) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    raise ValueError("Ожидается дата в формате ГГГГ-ММ-ДД")


LessonDate = Annotated[date, BeforeValidator(_parse_lesson_date)]
LessonType = Literal["lecture", "practice", "lab", "seminar", "exam", "consultation"]


class LessonCreate(BaseModel):
    schedule_entry_external_id: str | None = None
    date: LessonDate
    pair_number: int = Field(ge=1, le=10, strict=True)
    lesson_type: LessonType
    topic: Annotated[str, Field(max_length=500)] | SkipJsonSchema[None] = None
    homework: Annotated[str, Field(max_length=5000)] | SkipJsonSchema[None] = None
    comment: (
        Annotated[
            str,
            Field(
                max_length=2000,
                description="Непустое обоснование обязательно при отсутствии внешнего ID пары",
            ),
        ]
        | SkipJsonSchema[None]
    ) = None
    extra: StrictBool = False

    @field_validator("topic", "homework", "comment")
    @classmethod
    def validate_text(cls, value: str | None) -> str:
        if value is None or "\x00" in value:
            raise ValueError("Ожидается строка без нулевых символов")
        return value


class LessonPatch(BaseModel):
    topic: Annotated[str, Field(max_length=500)] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    lesson_type: LessonType | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    homework: Annotated[str, Field(max_length=5000)] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    comment: Annotated[str, Field(max_length=2000)] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )

    @field_validator("topic", "lesson_type", "homework", "comment", mode="before")
    @classmethod
    def reject_null_or_nul(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and "\x00" in value):
            raise ValueError("Ожидается строка без нулевых символов")
        return value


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
    lesson_type: LessonType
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


class GradeWriteFields(BaseModel):
    value: str = Field(max_length=10)
    comment: Annotated[str, Field(max_length=500)] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )

    @field_validator("value", "comment")
    @classmethod
    def validate_text(cls, value: str | None) -> str:
        if value is None or "\x00" in value:
            raise ValueError("Ожидается строка без нулевых символов")
        return value


class GradeBulkItem(GradeWriteFields):
    """Одна запись массового запроса оценок."""

    student_id: UUID
    lesson_id: UUID | None = Field(default_factory=lambda: None)
    grade_type: GradeType
    weight: Annotated[Decimal, WithJsonSchema({"type": "number"}, mode="validation")] = Field(
        default=Decimal("1.0"), json_schema_extra={"default": 1.0}
    )

    @field_validator("weight", mode="before")
    @classmethod
    def require_numeric_weight(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            raise ValueError("Вес должен быть числом")
        return value


class GradeBulkRequest(BaseModel):
    """Массовый запрос с ограничением количества записей."""

    items: list[SkipValidation[GradeBulkItem]] = Field(max_length=500)


class GradePatchRequest(GradeWriteFields):
    """Новые значение и комментарий к оценке."""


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
