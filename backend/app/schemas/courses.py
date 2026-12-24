"""Контракты дисциплин и публичных метаданных редакций."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

type DocumentKind = Literal["rpd", "fos"]


class Course(BaseModel):
    """Закрепление в журнале с названием из последней синхронизации."""

    offering_id: UUID
    curriculum_unit_id: UUID
    teacher_id: UUID
    group_id: str
    period_id: UUID
    title: str | None


class VersionInfo(BaseModel):
    """Редакция без имени автора и внутреннего ключа хранилища."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    offering_id: UUID
    version: int
    size: int
    sha256: str
    created_at: datetime
