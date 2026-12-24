"""Контракты снимка и итогов учебной нагрузки."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class WorkloadQuery(BaseModel):
    """Область запрашиваемого учебного периода."""

    model_config = ConfigDict(extra="forbid")
    teacher_id: UUID
    period_id: UUID
    offering_id: UUID | None = None


class WorkloadSupplement(BaseModel):
    """Назначенная доплата с единицей исходного значения и суммой в рублях."""

    kind: Literal["compensation", "incentive"]
    date_from: date
    date_to: date | None
    amount_rub: Decimal | None = Field(allow_inf_nan=False)
    value: Decimal | None = Field(allow_inf_nan=False)
    unit: Literal["rub", "base_percent", "base_factor", "monthly_fund_percent"]


class WorkloadRate(BaseModel):
    """Доля штатной ставки и доля периода по одному назначению."""

    staff_rate: Decimal | None = Field(ge=0)
    period_fraction: Decimal = Field(ge=0)


class WorkloadDetails(BaseModel):
    """Строки источника с ключами для исключения повторов в общем потоке."""

    part: UUID
    registry: UUID
    items: dict[int, int]
    rates: dict[int, WorkloadRate]
    supplements: dict[int, WorkloadSupplement]


class WorkloadHours(BaseModel):
    """Академические часы и отклонение факта от плана."""

    planned_hours: Decimal
    actual_hours: Decimal
    delta_hours: Decimal = Field(description="Факт минус план в академических часах")


class WorkloadDiscipline(WorkloadHours):
    """Часы реализации дисциплины с полным объёмом общих занятий."""

    offering_id: UUID
    curriculum_unit_id: UUID


class WorkloadResponse(BaseModel):
    """Нагрузка преподавателя за полный учебный период без повторного учёта потоков."""

    teacher_id: UUID
    period_id: UUID
    date_from: date
    date_to: date
    as_of: datetime
    disciplines: list[WorkloadDiscipline]
    totals: WorkloadHours
    rates: list[WorkloadRate] | None = Field(
        default=None, description="Только преподавателю с правом на ставки"
    )
    supplements: list[WorkloadSupplement] | None = Field(
        default=None, description="Только преподавателю с правом на доплаты"
    )
