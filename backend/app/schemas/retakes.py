"""Контракт истории и переходов пересдач."""

from datetime import date
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.retakes import RetakeState


class RetakeResponse(BaseModel):
    """Попытка с известными реквизитами источника."""

    id: UUID
    assessment_id: UUID
    attempt_number: int | None
    scheduled_date: date | None
    state: RetakeState | None
    result: str | None
    status_label: str | None


class RetakeList(BaseModel):
    """История попыток одной аттестации."""

    student_id: UUID
    assessment_id: UUID
    attempts: list[RetakeResponse]


class RetakeTransition(BaseModel):
    """Ожидаемая стадия, целевая стадия и основание изменения."""

    model_config = ConfigDict(extra="forbid")
    expected_state: RetakeState | None
    state: RetakeState
    reason: str = Field(min_length=10, max_length=300)

    @field_validator("reason", mode="before")
    @classmethod
    def normalize_reason(cls, value: object) -> object:
        """Очистить причину до проверки длины и отклонить NUL."""
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("Причина не должна содержать NUL")
            return value.strip()
        return value
