"""Модели работ, версий файлов и рецензий."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ThesisWork(Base):
    """Курсовая или выпускная работа студента."""

    __tablename__ = "thesis_work"
    __table_args__ = (
        Index("ix_thesis_work_student_status", "student_id", "status"),
        Index("ix_thesis_work_supervisor_status", "supervisor_id", "status"),
        CheckConstraint("type IN ('course', 'vkr')", name="ck_thesis_work_type"),
        CheckConstraint(
            "status IN ('draft', 'submitted', 'in_review', 'rework', 'approved', "
            "'admitted', 'defended', 'rejected')",
            name="ck_thesis_work_status",
        ),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    type: Mapped[str] = mapped_column(String(16))
    student_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    supervisor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    admitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)


class ThesisVersion(Base):
    """Неизменяемая по номеру версия файла работы."""

    __tablename__ = "thesis_version"
    __table_args__ = (
        UniqueConstraint("work_id", "n", name="uq_thesis_version_work_n"),
        CheckConstraint("n > 0", name="ck_thesis_version_number_positive"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.thesis_work.id"))
    n: Mapped[int] = mapped_column(Integer)
    file_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ThesisReview(Base):
    """Рецензия на конкретную версию работы."""

    __tablename__ = "thesis_review"
    __table_args__ = (
        Index("ix_thesis_review_version_id", "version_id"),
        CheckConstraint("decision IN ('approve', 'rework', 'reject')", name="ck_thesis_review_decision"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.thesis_version.id"))
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    body: Mapped[str] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(String(16))
