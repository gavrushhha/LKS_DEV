"""Контракты локального представления электронной ведомости."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

StatementKind = Literal["regular", "individual", "exam_sheet", "retake_1", "retake_2", "academic_difference"]
StatementAction = Literal["fill", "refresh_rating", "submit", "sign", "close"]
RATING_KINDS = frozenset({"regular", "individual", "exam_sheet", "retake_1"})
StatementMasterVersion = Annotated[int, Field(ge=1, le=2147483647, strict=True)]


class StatementRow(BaseModel):
    """Сохранённый результат студента без локального пересчёта БРС."""

    model_config = ConfigDict(extra="forbid")
    source_slot_id: str = Field(min_length=1, max_length=64)
    student_id: UUID
    group_id: str = Field(min_length=1, max_length=64)
    student_name: str = Field(min_length=1, max_length=500)
    current_rating: str | None = Field(default=None, max_length=64)
    final_mark: str | None = Field(default=None, max_length=64)
    total: str | None = Field(default=None, max_length=64)
    admitted: bool | None = None
    final_points: float | None = Field(default=None, allow_inf_nan=False)
    final_points_entered: bool = False
    calculation_state: Literal["manual", "calculated", "stale"] = "manual"
    calculation_points: float | None = Field(default=None, allow_inf_nan=False)
    unobserved_fields: frozenset[
        Literal["total", "final_points_entered", "calculation_state", "calculation_points"]
    ] = Field(default_factory=frozenset, exclude=True)


class SourceStatement(BaseModel):
    """Проверенное адаптером представление мастер-ведомости."""

    model_config = ConfigDict(extra="forbid")
    source_guid: UUID
    source_identity_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    offering_id: UUID
    period_id: UUID
    kind: StatementKind
    source_status: str = Field(min_length=1, max_length=64)
    workflow_state: Literal["draft", "formed", "signed", "closed"] | None = None
    workflow_revision: int = Field(default=1, ge=1, strict=True)
    version: StatementMasterVersion
    number: str | None = Field(default=None, max_length=128)
    discipline: str = Field(min_length=1, max_length=500)
    period: str = Field(min_length=1, max_length=500)
    rows: list[StatementRow] = Field(max_length=10000)
    formed_at: datetime | None = None
    fixed_at: datetime | None = None
    signed_at: datetime | None = None
    signature_stub: bool = False
    source_signature_confirmed: bool = Field(default=False, strict=True)
    signature_observed: bool = Field(default=False, exclude=True)
    unobserved_fields: frozenset[Literal["template_id"]] = Field(default_factory=frozenset, exclude=True)
    signed_by: UUID | None = None
    closed_at: datetime | None = None
    template_id: str = Field(default="lks_v1", min_length=1, max_length=128)

    @field_validator("formed_at", "fixed_at", "signed_at", "closed_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime | None) -> datetime | None:
        """Сохранить момент времени и нормализовать метаданные ведомости в UTC."""
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("Часовой пояс метаданных ведомости обязателен")
            return value.astimezone(UTC)
        return None

    @model_validator(mode="after")
    def validate_rows(self) -> "SourceStatement":
        """Проверить уникальность строк и отсутствие неприменимого рейтинга."""
        if len({r.source_slot_id for r in self.rows}) != len(self.rows):
            raise ValueError("Повтор идентификатора строки источника")
        if self.kind not in RATING_KINDS and any(r.current_rating is not None for r in self.rows):
            raise ValueError("Этот вид ведомости не учитывает текущий рейтинг")
        return self


class StatementImport(BaseModel):
    """Ссылка на уже существующую мастер-ведомость."""

    model_config = ConfigDict(extra="forbid")
    source_guid: UUID
    revision: StatementMasterVersion


class StatementResponse(SourceStatement):
    """Карточка сохранённой ведомости с локальным идентификатором."""

    id: UUID
    imported_at: datetime

    @field_validator("imported_at")
    @classmethod
    def normalize_imported_at(cls, value: datetime) -> datetime:
        """Нормализовать время импорта для выдачи в UTC."""
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Часовой пояс импорта обязателен")
        return value.astimezone(UTC)


class StatementListItem(BaseModel):
    """Метаданные ведомости в разрешённой области чтения."""

    id: UUID
    source_guid: UUID
    offering_id: UUID
    period_id: UUID
    source_status: str
    kind: StatementKind
    version: StatementMasterVersion
    number: str | None


class StatementPage(BaseModel):
    """Страница с подсчётом только разрешённых ведомостей."""

    items: list[StatementListItem]
    total: int
    next_cursor: str | None = None


class StatementRowChange(BaseModel):
    """Явно переданный результат существующей строки без изменения её идентичности."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    source_slot_id: str = Field(min_length=1, max_length=64)
    final_mark: str | None = Field(default=None, max_length=64)
    final_points: float | None = None

    @field_validator("final_points", mode="before")
    @classmethod
    def require_json_number(cls, value: object) -> object:
        """Отклонить bool и числовые строки до расчёта."""
        if value is not None and type(value) not in {int, float}:
            raise ValueError("Баллы должны быть JSON-числом или null")
        return value


class StatementMutation(BaseModel):
    """Ожидаемая предметная версия и значения для согласованного адаптера."""

    model_config = ConfigDict(extra="forbid")
    revision: StatementMasterVersion
    values: dict[str, str | None] = Field(default_factory=dict, max_length=1000)
    rows: list[StatementRowChange] = Field(default_factory=list, max_length=10000)
    workflow_revision: int | None = Field(default=None, ge=1, strict=True)
    reason: str | None = Field(default=None, max_length=1000, pattern=r"^[^\u0000]*$")


StatementRevisionAction = Literal["return", "annul", "reopen"]


class StatementRevisionRequest(BaseModel):
    """Предметная и локальная версии с обязательным основанием действия УО."""

    model_config = ConfigDict(extra="forbid")
    revision: StatementMasterVersion
    workflow_revision: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=10, max_length=1000)

    @field_validator("reason", mode="before")
    @classmethod
    def validate_reason(cls, value: object) -> object:
        """Проверить длину после trim и исключить NUL."""
        if isinstance(value, str):
            value = value.strip()
            if "\x00" in value or not 10 <= len(value) <= 1000:
                raise ValueError("Причина должна содержать 10–1000 символов без NUL")
        return value


class StatementVersionInfo(BaseModel):
    """Открытая редакция или неизменяемый архив в области доступа пользователя."""

    workflow_revision: int
    workflow_state: str
    archived: bool
    action: str
    created_at: datetime
    reason: str | None = None


class StatementExportRequest(BaseModel):
    """Формат и необязательная точная архивная редакция выгрузки."""

    model_config = ConfigDict(extra="forbid")
    format: Literal["pdf", "xlsx"]
    workflow_revision: int | None = Field(default=None, ge=1, le=2147483647, strict=True)


class StatementFileResponse(BaseModel):
    """Сохранённый файл и ссылка с исходным сроком действия 900 секунд."""

    file_id: UUID
    statement_id: UUID
    workflow_revision: int
    media_type: str
    size_bytes: int
    sha256: str
    template_id: str
    expires_at: datetime
    download_url: str
