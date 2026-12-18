"""Схемы параметров и каталога отчётов."""

import re
from datetime import date
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.report_types import ReportFormat, ReportType


class ReportParameters(BaseModel):
    """Область отчёта и необязательные границы периода."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    offering_id: UUID
    date_from: date | None = Field(default=None, alias="from", description="Начало периода")
    date_to: date | None = Field(
        default=None, alias="to", description="Конец периода, не ранее начала"
    )

    @model_validator(mode="after")
    def validate_period(self) -> "ReportParameters":
        """Проверить порядок границ периода."""
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Начало периода не может быть позже его окончания")
        return self


class ReportExportRequest(BaseModel):
    """Вид, параметры и формат синхронного отчёта."""

    model_config = ConfigDict(extra="forbid")
    type: ReportType
    params: ReportParameters
    format: ReportFormat


class ReportScheduleCreate(BaseModel):
    """Параметры ручного расписания без автоматического запуска."""

    model_config = ConfigDict(extra="forbid")
    cron_expression: str = Field(min_length=9, max_length=128)
    request: ReportExportRequest

    @field_validator("cron_expression")
    @classmethod
    def validate_cron(cls, value: str) -> str:
        """Проверить пять числовых полей cron с диапазонами и шагами."""
        fields = value.split()
        if len(fields) != 5:
            raise ValueError("Cron должен содержать пять полей")
        for field, (low, high) in zip(fields, ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7)), strict=True):
            for item in field.split(","):
                match = re.fullmatch(r"(\*|\d+)(?:-(\d+))?(?:/(\d+))?", item)
                if match is None or (match.group(1) == "*" and match.group(2)):
                    raise ValueError("Некорректное поле cron")
                start = low if match.group(1) == "*" else int(match.group(1))
                end = int(match.group(2)) if match.group(2) else (high if match.group(1) == "*" else start)
                step = int(match.group(3)) if match.group(3) else 1
                if not low <= start <= end <= high or step < 1:
                    raise ValueError("Значение поля cron вне допустимого диапазона")
        return " ".join(fields)


class ReportTemplate(BaseModel):
    """Шаблон заголовка и табличной части отчёта."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: ReportType
    title: str = Field(min_length=1, max_length=100)
    sheet_name: str = Field(min_length=1, max_length=31)
    version: int = Field(ge=1)

    @field_validator("sheet_name")
    @classmethod
    def validate_sheet_name(cls, value: str) -> str:
        """Отклонить имена листов, недопустимые в Excel."""
        if any(char in value for char in '[]:*?/\\') or value.startswith("'") or value.endswith("'"):
            raise ValueError("Недопустимое имя листа Excel")
        return value


class ReportTypeInfo(BaseModel):
    """Описание вида отчёта в каталоге."""

    type: ReportType
    name: str
    formats: list[ReportFormat]
    parameters_schema: dict[str, object]
    template_version: int
