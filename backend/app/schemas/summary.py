"""Публичная личная или групповая проекция сводки журнала."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import Ref
from app.schemas.dictionaries import GradingScale

RiskReason = Literal[
    "absence_basis_unconfirmed",
    "absence_denominator_zero",
    "admission_policy_unconfirmed",
    "empty_average_policy_unconfirmed",
]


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
            "Трёхзначный OR условий допуска и пропусков. null означает unknown только вместе "
            "с risk_status и risk_reasons. Множество занятий, N/D, обработка отметок, "
            "уважительных причин и D=0 для бизнес-ветки пропусков ещё не согласованы."
        )
    )
    risk_status: Literal["known", "unknown"] = "known"
    risk_reasons: list[RiskReason] = Field(default_factory=list)
    calculation_status: Literal["calculated", "partial"] = "calculated"
    source_allowed: bool | None = None
    script_hash: str | None = None
    rule_revision: str | None = None
    rule_imported_at: datetime | None = None
    module_ratings: dict[str, float | None] = Field(default_factory=dict)
    attendance_points: float | None = None
    attendance_percent: float | None = None

    @model_validator(mode="after")
    def validate_unknown_risk(self) -> "StudentSummary":
        """Не выдавать неизвестный risk как молчаливый null либо рассчитанный false."""
        if self.risk is None and (self.risk_status != "unknown" or not self.risk_reasons):
            raise ValueError("Для неизвестного риска нужны явное состояние и причина")
        if self.risk is not None and self.risk_status != "known":
            raise ValueError("Достоверный риск должен иметь состояние known")
        return self


class JournalSummary(BaseModel):
    """Сводка без чужих строк и неописанных полей групповых агрегатов."""

    offering_id: UUID
    grading_scale: GradingScale | None
    students: list[StudentSummary]
