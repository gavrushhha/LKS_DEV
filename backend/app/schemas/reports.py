"""Схемы параметров и каталога отчётов."""

import re
from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.domain.report_types import ReportFormat, ReportJobStatus, ReportType


class ReportOfferingParameters(BaseModel):
    """Параметры отчёта по выбранной дисциплине."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    offering_id: UUID


class ReportParameters(ReportOfferingParameters):
    """Входные параметры отчёта с проверкой границ запрошенного периода."""

    # Сохраняем обработку прежних входов, пока доступные источники отклоняют фильтр периода.
    date_from: SkipJsonSchema[date | None] = Field(default=None, alias="from")
    date_to: SkipJsonSchema[date | None] = Field(default=None, alias="to")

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


class ReportJobAccepted(BaseModel):
    """Идентификатор и состояние фонового задания отчёта."""

    job_id: UUID
    status: ReportJobStatus


class ReportJobInfo(BaseModel):
    """Состояние задания, ошибка обработки и срок действия файла."""

    id: UUID
    status: ReportJobStatus
    error_code: str | None
    expires_at: datetime | None


class ReportScheduleCreated(BaseModel):
    """Идентификатор сохранённого dev-расписания."""

    id: UUID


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
        if any(char in value for char in "[]:*?/\\") or value.startswith("'") or value.endswith("'"):
            raise ValueError("Недопустимое имя листа Excel")
        return value


class ReportTypeInfo(BaseModel):
    """Описание вида отчёта в каталоге."""

    type: ReportType
    name: str
    formats: list[ReportFormat]
    parameters_schema: dict[str, object]
    template_version: int
