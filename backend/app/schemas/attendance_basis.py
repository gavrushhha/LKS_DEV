"""Явное локальное подтверждение фактов основания посещаемости."""

from datetime import datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class AttendanceBasisItem(BaseModel):
    """Подтверждаемые факты занятия конкретного зачисленного студента."""

    model_config = ConfigDict(extra="forbid")
    student_id: UUID
    lesson_id: UUID
    is_class: bool | None = None
    required: bool | None = None
    cancelled: bool | None = None
    completed: bool | None = None
    completed_at: AwareDatetime | None = None


class AttendanceBasisRequest(BaseModel):
    """Ограниченное атомарное подтверждение текущего журнала."""

    model_config = ConfigDict(extra="forbid")
    items: list[AttendanceBasisItem] = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000, pattern=r"^[^\u0000]*$")


class AttendanceBasisResponse(AttendanceBasisItem):
    """Сохранённое основание с серверным происхождением и версией."""

    revision: str
    provenance: str
    confirmed_by: UUID
    observed_at: datetime
