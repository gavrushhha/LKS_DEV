"""Схемы расписания (ТЗ, 4.3)."""

from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.core.config import settings
from app.schemas.common import PageMeta, Ref


class SourceInfo(BaseModel):
    """Сведения об источнике и времени чтения записи расписания."""

    system: str = "tandem"
    updated_at: datetime | None = None
    fetched_at: datetime | None = None

    @field_validator("updated_at", mode="after")
    @classmethod
    def confirm_update_timezone(cls, value: datetime | None) -> datetime | None:
        """Нормализовать дату источника, включая ответы из прежнего кэша."""
        if value is None or value.utcoffset() is not None:
            return value
        offset = settings.tandem_source_utc_offset_minutes
        return None if offset is None else value.replace(tzinfo=timezone(timedelta(minutes=offset)))


class ScheduleEntry(BaseModel):
    """Занятие расписания — read-only проекция источника."""

    id: str
    date: date
    pair_number: int = Field(ge=1, le=10)
    starts_at: str | None = None
    ends_at: str | None = None
    week_parity: Literal["odd", "even", "every"] = "every"
    lesson_type: str | None = None
    discipline: Ref | None = None
    group: Ref | None = None
    teacher: Ref | None = None
    room: Ref | None = None
    subgroup: int | None = None
    is_cancelled: bool = False
    cancellation_reason: str | None = None
    source: SourceInfo = SourceInfo()

    @model_validator(mode="after")
    def validate_interval(self) -> "ScheduleEntry":
        """Отклонить некорректный интервал, в том числе из прежнего кэша."""
        if self.starts_at is not None and self.ends_at is not None and self.starts_at >= self.ends_at:
            raise ValueError("Окончание занятия должно быть позже начала")
        return self


class ScheduleList(BaseModel):
    """Страница занятий расписания с метаданными пагинации."""

    items: list[ScheduleEntry] = []
    meta: PageMeta = PageMeta()
    # Подтверждённое время актуальности. Нужно для статуса источника.
    data_as_of: datetime | None = Field(default=None, exclude=True, repr=False)


class BellPair(BaseModel):
    """Номер пары и местное время звонков внутри одной сетки."""

    number: int = Field(ge=1, le=10)
    starts_at: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    ends_at: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")

    @model_validator(mode="after")
    def validate_interval(self) -> "BellPair":
        """Проверить положительную длительность пары в пределах суток."""
        if self.starts_at >= self.ends_at:
            raise ValueError("Окончание пары должно быть позже начала")
        return self


class BellSchedule(BaseModel):
    """Активная сетка звонков с общей подписью и парами по возрастанию номера."""

    id: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    name: str
    pairs: list[BellPair]

    @model_validator(mode="after")
    def validate_schedule(self) -> "BellSchedule":
        """Проверить ID, общую подпись и отсутствие конфликтов в копиях каталога."""
        numbers = [pair.number for pair in self.pairs]
        if int(self.id) >= 2**63 or numbers != sorted(set(numbers)):
            raise ValueError("Некорректный идентификатор или порядок пар")
        if not self.name.strip() or self.name not in settings.bell_schedule_public_titles:
            self.name = f"Сетка {self.id}"
        return self


class RoomBusyInterval(BaseModel):
    """Занятый интервал аудитории из подтверждённого занятия."""

    pair_number: int = Field(ge=1, le=10)
    starts_at: str | None = None
    ends_at: str | None = None
    group: Ref | None = None
    discipline: Ref | None = None


class RoomOccupancy(BaseModel):
    """Занятость аудитории и незанятые номера пар в диапазоне ТЗ 1–10."""

    date: date
    busy: list[RoomBusyInterval]
    free_pairs: list[int]


class ScheduleDay(BaseModel):
    """Занятия одного дня в текущей странице расписания."""

    date: date
    items: list[ScheduleEntry]


class ScheduleByDay(BaseModel):
    """Страница расписания с группировкой занятий по дням."""

    items: list[ScheduleDay]
    meta: PageMeta


def _stored_timestamp(fields: dict[str, str], name: str) -> datetime | None:
    """Разобрать метку времени с часовым поясом из сохранённых полей статуса."""
    raw_value = fields.get(name)
    if raw_value is None:
        return None
    try:
        timestamp = datetime.fromisoformat(raw_value)
    except ValueError:
        return None
    return timestamp if timestamp.utcoffset() is not None else None


class SourceStatus(BaseModel):
    """Состояние источника расписания (ТЗ, 5.5)."""

    mode: Literal["replica", "snapshot"] = Field(
        default_factory=lambda: settings.tandem_mode,
        description="replica — чтение из реплики источника, snapshot — из локального снимка",
    )
    last_success_at: datetime | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    last_attempt_at: datetime | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    lag_seconds: int | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    is_stale: bool = Field(default_factory=lambda: True)
    source_schema_version: str | None = None
    last_error: str | None = Field(default=None, exclude=True)

    @classmethod
    def from_stored_fields(cls, fields: dict[str, str], *, now: datetime) -> "SourceStatus":
        """Восстановить состояние источника расписания из сохранённых полей."""
        data: dict[str, object] = {
            "mode": settings.tandem_mode,
            "last_error": fields.get("last_error"),
            "source_schema_version": settings.tandem_schema_version,
            "is_stale": True,
        }
        last_attempt_at = _stored_timestamp(fields, "last_attempt_at")
        if last_attempt_at is not None:
            data["last_attempt_at"] = last_attempt_at
        last_success_at = _stored_timestamp(fields, "last_success_at")
        if last_success_at is not None:
            data["last_success_at"] = last_success_at
            data_as_of = _stored_timestamp(fields, "data_as_of")
            if data_as_of is not None and data_as_of <= last_success_at:
                age = now - data_as_of
                if age >= timedelta(0):
                    data["lag_seconds"] = int(age.total_seconds())
                    data["is_stale"] = age > timedelta(hours=24)
        return cls.model_validate(data)
