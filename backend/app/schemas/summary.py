"""Публичная личная или групповая проекция сводки журнала."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import Ref
from app.schemas.dictionaries import GradingScale

RiskReason = Literal[
    "risk_policy_unconfirmed",
    "absence_basis_unconfirmed",
    "absence_denominator_zero",
    "admission_policy_unconfirmed",
    "empty_average_policy_unconfirmed",
    "absence_basis_unavailable",
    "attendance_marks_missing",
    "no_completed_lessons",
    "empty_average",
]


class RiskAttendanceBasis(BaseModel):
    """Подтверждённые счётчики и неизвестные части основания бизнес-риска."""

    model_config = ConfigDict(extra="forbid")
    numerator: int
    confirmed_denominator: int
    unknown_lessons: int
    unmarked_lessons: int
    revisions: list[str]
    provenance: list[str]


class StudentSummary(BaseModel):
    """Результат расчётного провайдера для одной разрешённой строки."""

    model_config = ConfigDict(extra="forbid")

    student: Ref
    avg: float | None
    brs_points: float | None
    grades_count: int
    absences: int
    lates: int
    risk: bool | None = Field(
        description=(
            "Риск по правилам конкретной дисциплины. Пока политика не согласована, возвращается "
            "null с risk_status=unknown и причиной risk_policy_unconfirmed. Рейтинг и факты "
            "посещаемости доступны независимо от готовности политики риска."
        )
    )
    risk_status: Literal["known", "unknown"]
    risk_reasons: list[RiskReason]
    calculation_status: Literal["calculated", "partial"]
    source_allowed: bool | None
    script_hash: str
    rule_revision: str
    rule_imported_at: datetime
    module_ratings: dict[str, float | None] = Field(default_factory=dict)
    attendance_points: float | None = None
    attendance_percent: float | None = None
    risk_policy_version: str
    risk_below_admission: bool | None
    risk_absence_excess: bool | None
    risk_basis: RiskAttendanceBasis

    @model_validator(mode="after")
    def validate_unknown_risk(self) -> "StudentSummary":
        """Не выдавать неизвестный risk как молчаливый null либо рассчитанный false."""
        if self.risk is None and (self.risk_status != "unknown" or not self.risk_reasons):
            raise ValueError("Для неизвестного риска нужны явное состояние и причина")
        if self.risk is not None and self.risk_status != "known":
            raise ValueError("Достоверный риск должен иметь состояние known")
        if self.risk is None and self.calculation_status != "partial":
            raise ValueError("Неизвестный риск требует частичного результата")
        return self


class JournalSummary(BaseModel):
    """Сводка без чужих строк и неописанных полей групповых агрегатов."""

    offering_id: UUID
    grading_scale: GradingScale | None
    students: list[StudentSummary]
