"""Внутренние контракты регистрации и чтения статуса документа в СЭД."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

SedProviderName = Literal["stub", "real"]
SedStatus = Literal["registered", "completed", "rejected"]


class DocSedAttachment(BaseModel):
    """Метаданные подтверждённого вложения без байтов и ссылок загрузки."""

    id: UUID
    filename: str
    media_type: str
    size_bytes: int


class DocSedDocument(BaseModel):
    """Внутренний снимок документа для заменяемого провайдера."""

    model_config = ConfigDict(extra="forbid")
    doc_id: UUID
    owner_teacher_id: UUID
    type: str
    title: str
    attachments: list[DocSedAttachment]


class DocSedResult(BaseModel):
    """Внешний идентификатор и независимое от согласования состояние СЭД."""

    model_config = ConfigDict(from_attributes=True)
    doc_id: UUID
    provider: SedProviderName
    external_id: str
    status: SedStatus
