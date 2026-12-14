"""Контракты версий шаблонов и явных переходов настроек БРС."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.brs import GradingRules
from app.schemas.dictionaries import GradingScale, GradingScaleCreate

Weight = Annotated[float, Field(ge=0, le=70, allow_inf_nan=False)]


class GradingScaleVersionResponse(GradingScale):
    """Неизменяемая версия локального шаблона и состояние выбора."""

    family_id: UUID
    version: int
    archived: bool


class GradingScaleReplace(GradingScaleCreate):
    """Полная новая редакция шаблона без автоматического переноса использующих offerings."""


class SchemeAssign(BaseModel):
    """Явный выбор шаблона для новой draft-редакции offering."""

    model_config = ConfigDict(extra="forbid")
    scale_id: UUID


class SchemeWeights(BaseModel):
    """Редактируемые коэффициенты без произвольной подмены скрипта/идентичности."""

    model_config = ConfigDict(extra="forbid")
    answer_weight: Weight
    attendance_weight: Weight
    control_action_weight: Weight
    event_weights: dict[UUID, Weight]
    use_brs_in_session: bool


class SchemeAction(BaseModel):
    """Явно выбранная редакция и основание перехода."""

    model_config = ConfigDict(extra="forbid")
    revision_id: UUID
    reason: str | None = Field(default=None, max_length=2000, pattern=r"^[^\u0000]*$")


class SchemeRevisionResponse(BaseModel):
    """Настройки разрешённого offering без контингента и чужих оценок."""

    id: UUID
    offering_id: UUID
    version: int
    scale_id: UUID
    status: Literal["draft", "review", "approved", "applied", "returned", "recalled"]
    source_revision: str
    active: bool
    weights: SchemeWeights | None
    script_hash: str
    created_at: datetime


class OfferingSchemeResponse(BaseModel):
    """Применимые правила и доступные редакции без студенческих строк."""

    offering_id: UUID
    scale_id: UUID | None
    source_revision: str | None
    rules: GradingRules | None
    revisions: list[SchemeRevisionResponse]
