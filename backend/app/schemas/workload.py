"""Контракты снимка и итогов учебной нагрузки."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorkloadFilter(BaseModel):
    """Период или включительный диапазон календарных дат."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    teacher_id: UUID | None = Field(default=None, description="По умолчанию сам преподаватель")
    period_id: UUID | None = None
    offering_id: UUID | None = Field(default=None, description="Детализация по одному назначению")
    date_from: date | None = Field(default=None, alias="from")
    date_to: date | None = Field(default=None, alias="to")

    @model_validator(mode="after")
    def check_window(self) -> Self:
        """Проверить полноту периода и порядок дат."""
        if (self.date_from is None) != (self.date_to is None):
            raise ValueError("Нужны обе даты")
        if self.date_from is None and self.period_id is None:
            raise ValueError("Нужен учебный период или диапазон дат")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("Начало периода позже окончания")
        return self


class WorkloadDetailFilter(WorkloadFilter):
    """Детализация по конкретному назначению."""

    offering_id: UUID


class WorkloadExportFilter(WorkloadFilter):
    """Параметры формирования файла нагрузки."""

    format: Literal["xlsx"] = "xlsx"


class WorkloadQuery(BaseModel):
    """Область запрашиваемого учебного периода."""

    model_config = ConfigDict(extra="forbid")
    teacher_id: UUID
    period_id: UUID | None
    offering_id: UUID | None = None
    date_from: date | None = None
    date_to: date | None = None


class WorkloadSupplement(BaseModel):
    """Назначенная доплата с единицей исходного значения и суммой в рублях."""

    period_id: UUID | None = Field(default=None, description="Период при сводке нескольких периодов")
    kind: Literal["compensation", "incentive"]
    date_from: date
    date_to: date | None
    amount_rub: Decimal | None = Field(allow_inf_nan=False)
    value: Decimal | None = Field(allow_inf_nan=False)
    unit: Literal["rub", "base_percent", "base_factor", "monthly_fund_percent"]


class WorkloadRate(BaseModel):
    """Доля штатной ставки и доля периода по одному назначению."""

    period_id: UUID | None = Field(default=None, description="Период при сводке нескольких периодов")
    staff_rate: Decimal | None = Field(ge=0)
    period_fraction: Decimal = Field(ge=0)


class WorkloadItem(BaseModel):
    """Связь вида работы со ставкой и доплатами по должности."""

    work_type: str = Field(min_length=1, max_length=255)
    assignment: int
    payments: list[int]


class WorkloadDetails(BaseModel):
    """Строки источника с ключами для исключения повторов в общем потоке."""

    source: Literal["tandem", "demo"] = "tandem"
    part: UUID
    registry: UUID
    items: dict[int, int]
    links: dict[int, WorkloadItem] = Field(default_factory=dict)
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


class WorkloadBreakdown(BaseModel):
    """Часы назначения по виду работы с кадровыми данными по отдельному праву."""

    offering_id: UUID
    period_id: UUID
    plan_from: date
    plan_to: date
    work_type: str
    hours_plan: Decimal
    hours_fact: Decimal
    delta: Decimal = Field(description="Факт за выбранные даты минус полный план пересечённого периода")
    rate: list[WorkloadRate] | None = None
    extras: list[WorkloadSupplement] | None = None


class WorkloadResponse(BaseModel):
    """Нагрузка преподавателя за выбранный интервал без повторного учёта потоков."""

    teacher_id: UUID
    period_id: UUID | None
    date_from: date
    date_to: date
    as_of: datetime
    plan_coverage: Literal["full", "partial", "empty"] = Field(
        description="При partial план охватывает весь пересечённый период, факт только даты запроса"
    )
    breakdown: list[WorkloadBreakdown]
    disciplines: list[WorkloadDiscipline]
    totals: WorkloadHours
    rates: list[WorkloadRate] | None = Field(
        default=None, description="Только преподавателю с правом на ставки"
    )
    supplements: list[WorkloadSupplement] | None = Field(
        default=None, description="Только преподавателю с правом на доплаты"
    )
