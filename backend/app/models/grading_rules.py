"""Локальный проверенный снимок правил БРС с внешней идентичностью."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class GradingRuleSnapshot(Base):
    """Выбранные настройки источника, привязанные к конкретной локальной реализации."""

    __tablename__ = "grading_rule_snapshot"

    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    source_journal_guid: Mapped[UUID] = mapped_column(Uuid)
    bound_period_id: Mapped[UUID] = mapped_column(Uuid)
    bound_curriculum_unit_id: Mapped[UUID] = mapped_column(Uuid)
    bound_group_id: Mapped[str] = mapped_column(String(64))
    revision: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    source_imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GradingStudentSource(Base):
    """Подтверждённая per-offering связь локального студента с контингентом источника."""

    __tablename__ = "grading_student_source"

    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    student_id: Mapped[UUID] = mapped_column(ForeignKey("education.journal_student.id"), primary_key=True)
    source_student_guid: Mapped[UUID] = mapped_column(Uuid)
    source_journal_guid: Mapped[UUID] = mapped_column(Uuid)
    source_group_id: Mapped[str] = mapped_column(String(64))
    source_wpe_id: Mapped[str] = mapped_column(String(64))
    source_wpe_guid: Mapped[UUID] = mapped_column(Uuid)


class GradingAttendanceBasis(Base):
    """Подтверждённое источником основание обязательности и завершения занятия для студента."""

    __tablename__ = "grading_attendance_basis"

    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    student_id: Mapped[UUID] = mapped_column(ForeignKey("education.journal_student.id"), primary_key=True)
    lesson_id: Mapped[UUID] = mapped_column(ForeignKey("education.lesson.id"), primary_key=True)
    source_journal_guid: Mapped[UUID | None] = mapped_column(Uuid)
    source_event_guid: Mapped[UUID | None] = mapped_column(Uuid)
    is_class: Mapped[bool | None] = mapped_column(Boolean)
    required: Mapped[bool | None] = mapped_column(Boolean)
    cancelled: Mapped[bool | None] = mapped_column(Boolean)
    completed: Mapped[bool | None] = mapped_column(Boolean)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    provenance: Mapped[str] = mapped_column(String(32))
    confirmed_by: Mapped[UUID] = mapped_column(Uuid)
