"""Публичная личная или групповая проекция сводки журнала."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.common import Ref
from app.schemas.dictionaries import GradingScale


class StudentSummary(BaseModel):
    """Результат расчётного провайдера для одной разрешённой строки."""

    model_config = ConfigDict(extra="forbid")

    student: Ref
    avg: float | None
    brs_points: float | None
    grades_count: int
    absences: int
    lates: int
    risk: bool


class JournalSummary(BaseModel):
    """Сводка без чужих строк и неописанных полей групповых агрегатов."""

    offering_id: UUID
    grading_scale: GradingScale | None
    students: list[StudentSummary]
