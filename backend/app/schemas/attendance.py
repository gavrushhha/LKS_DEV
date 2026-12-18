"""Схемы массовой отметки посещаемости."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SkipValidation, field_validator

AttendanceStatus = Literal["present", "absent", "late", "excused", "sick"]


class AttendanceBulkItem(BaseModel):
    """Одна явно переданная отметка студента."""

    student_id: UUID
    status: AttendanceStatus = "absent"


class AttendanceBulkRequest(BaseModel):
    """Отметки одного занятия с частичной валидацией строк."""

    lesson_id: UUID
    items: list[SkipValidation[AttendanceBulkItem]] = Field(max_length=200)

    reason: str | None = Field(
        default=None,
        max_length=2000,
        description="Необязательная причина изменения, сохраняемая в аудите независимо от даты занятия",
    )

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str | None) -> str | None:
        """Нормализовать причину и не допустить NUL в аудите."""
        if value is not None:
            if "\x00" in value:
                raise ValueError("Причина не должна содержать NUL")
            return value.strip()
        return None


class AttendanceRespectfulRequest(BaseModel):
    """Основание признания уже существующего пропуска уважительным."""

    model_config = ConfigDict(extra="forbid")
    sick_leave_id: UUID


class AttendanceRespectfulResult(BaseModel):
    """Подтверждённая уважительность пропуска без изменения статуса присутствия."""

    attendance_id: UUID
    lesson_id: UUID
    sick_leave_id: UUID
    respectful: bool
    changed: bool
