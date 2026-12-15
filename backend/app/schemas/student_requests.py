"""Контракты шаблонов и студенческих заявок."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.student_requests import RequestStatus


class TemplateResponse(BaseModel):
    """Опубликованная версия шаблона."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    code: str
    version: int
    title: str
    kind: str
    fields: dict[str, Any]


class RequestCreate(BaseModel):
    """Исходные поля черновика без клиентской области или владельца."""

    model_config = ConfigDict(extra="forbid")
    template_id: UUID
    answers: dict[str, Any] = Field(default_factory=dict)


class RequestUpdate(BaseModel):
    """Новый набор ответов редактируемого черновика."""

    model_config = ConfigDict(extra="forbid")
    answers: dict[str, Any]


class RequestResponse(BaseModel):
    """Доступная пользователю заявка."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    template_id: UUID
    student_id: UUID
    status: RequestStatus
    template_snapshot: dict[str, Any]
    answers: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class TransitionRequest(BaseModel):
    """Целевое состояние обработки."""

    model_config = ConfigDict(extra="forbid")
    status: Literal[RequestStatus.IN_PROGRESS, RequestStatus.READY, RequestStatus.ISSUED]


class StudyCertificateCreate(BaseModel):
    """Параметры заявки на справку об обучении."""

    model_config = ConfigDict(extra="forbid")
    template_id: UUID
    delivery: Literal["electronic", "paper"]
    pickup_location: str | None = Field(default=None, min_length=1, max_length=255)
