"""Схемы массовой отметки посещаемости Т9.1."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, SkipValidation

AttendanceStatus = Literal["present", "absent", "late", "excused", "sick"]


class AttendanceBulkItem(BaseModel):
    """Одна явно переданная отметка студента."""

    student_id: UUID
    status: AttendanceStatus = "absent"


class AttendanceBulkRequest(BaseModel):
    """Отметки одного занятия с частичной валидацией строк."""

    lesson_id: UUID
    items: list[SkipValidation[AttendanceBulkItem]] = Field(max_length=200)
