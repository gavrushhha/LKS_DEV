"""Запросы и ответы для личных справок о болезни."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator


class SickLeaveCreate(BaseModel):
    """Период болезни, согласие и ожидаемые параметры файла."""

    model_config = ConfigDict(extra="forbid")
    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")
    media_type: Literal["application/pdf", "image/jpeg", "image/png"]
    size_bytes: int = Field(gt=0, strict=True)
    consent: StrictBool = False
    note: str | None = Field(default=None, max_length=2000, pattern=r"^[^\u0000]*$")

    @model_validator(mode="after")
    def validate_period(self) -> "SickLeaveCreate":
        """Проверить включительный период справки."""
        if self.from_date > self.to_date:
            raise ValueError("Начало периода не может быть позже окончания")
        return self


class SickLeaveSubmit(BaseModel):
    """Явное согласие студента при отправке справки."""

    model_config = ConfigDict(extra="forbid")
    consent: StrictBool = False
    lesson_ids: list[UUID] | None = Field(
        default=None,
        max_length=200,
        description="Выбранные пропуски; null — все подходящие, [] — без привязки",
    )


class SickLeaveResult(BaseModel):
    """Личная карточка справки без ключей хранилища и ссылок загрузки."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
    id: UUID
    student_id: UUID
    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")
    file_id: UUID | None
    status: Literal["draft", "submitted"]
    consent_at: datetime | None
    note: str | None


class SickLeaveUploadForm(BaseModel):
    """Параметры подписанной POST-формы S3 с фиксированным типом и размером."""

    url: str
    fields: dict[str, str]
    expires_in: int = 900


class SickLeaveCreated(BaseModel):
    """Созданная справка и подписанная форма загрузки её файла."""

    sick_leave: SickLeaveResult
    upload: SickLeaveUploadForm


class SickLeaveList(BaseModel):
    """Страница собственных справок студента."""

    items: list[SickLeaveResult]
    next_cursor: UUID | None = None


class SickLeaveAbsence(BaseModel):
    """Собственный пропуск в периоде справки и состояние его привязки."""

    attendance_id: UUID
    lesson_id: UUID
    offering_id: UUID
    date: date
    pair_number: int
    status: Literal["absent", "excused", "sick"]
    respectful: bool
    linked: bool


class SickLeaveAbsenceList(BaseModel):
    """Страница пропусков, подходящих для собственной справки."""

    items: list[SickLeaveAbsence]
    next_cursor: UUID | None = None


class SickLeaveStaffFull(SickLeaveResult):
    """Полная карточка отправленной справки в подтверждённой группе сотрудника."""

    lesson_ids: list[UUID]


class SickLeaveStaffBrief(BaseModel):
    """Ограниченная карточка для преподавателя без медицинских полей и чужих занятий."""

    model_config = ConfigDict(populate_by_name=True)
    id: UUID
    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")
    status: Literal["submitted"]
    lesson_ids: list[UUID]


class SickLeaveStaffList(BaseModel):
    """Страница карточек с индивидуальным ограничением полей по области сотрудника."""

    items: list[SickLeaveStaffFull | SickLeaveStaffBrief]
    next_cursor: UUID | None = None
