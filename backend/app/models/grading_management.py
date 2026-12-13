"""Неизменяемые версии локальных шаблонов и согласование offering-схем."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class GradingScaleVersion(Base):
    """Метаданные версии шаблона без изменения прежней таблицы и DTO каталога."""

    __tablename__ = "grading_scale_version"
    __table_args__ = (UniqueConstraint("family_id", "version", name="uq_grading_scale_family_version"),)
    scale_id: Mapped[UUID] = mapped_column(ForeignKey("education.grading_scale.id"), primary_key=True)
    family_id: Mapped[UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_by: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OfferingGradingRevision(Base):
    """Редакция настроек с исходной версией правил и серверными участниками workflow."""

    __tablename__ = "offering_grading_revision"
    __table_args__ = (UniqueConstraint("offering_id", "version", name="uq_offering_grading_revision"),)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"))
    version: Mapped[int] = mapped_column(Integer)
    scale_id: Mapped[UUID] = mapped_column(ForeignKey("education.grading_scale.id"))
    status: Mapped[str] = mapped_column(String(16))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    source_revision: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[UUID] = mapped_column(Uuid)
    edited_by: Mapped[UUID] = mapped_column(Uuid)
    approved_by: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(2000))


class OfferingGradingBinding(Base):
    """Явно назначенная активная редакция без автоматического обновления ведомости."""

    __tablename__ = "offering_grading_binding"
    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    active_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("education.offering_grading_revision.id")
    )


class AppliedGradingScaleHistory(Base):
    """Подтверждённая прежняя активная связь, включая исходную до первого локального workflow."""

    __tablename__ = "applied_grading_scale_history"
    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    scale_id: Mapped[UUID] = mapped_column(ForeignKey("education.grading_scale.id"), primary_key=True)
    origin: Mapped[str] = mapped_column(String(32))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
