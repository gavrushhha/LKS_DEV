"""Справки о болезни, согласие студента и связи с занятиями."""

import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SickLeave(Base):
    """Справка студента с периодом болезни и согласием на обработку."""

    __tablename__ = "sick_leave"
    __table_args__ = (
        CheckConstraint('"from" <= "to"', name="ck_sick_leave_period"),
        CheckConstraint("status IN ('draft', 'submitted')", name="ck_sick_leave_status"),
        CheckConstraint(
            "status <> 'submitted' OR consent_at IS NOT NULL", name="ck_sick_leave_submitted_consent"
        ),
        CheckConstraint("status <> 'submitted' OR file_id IS NOT NULL", name="ck_sick_leave_submitted_file"),
        Index("ix_sick_leave_student_period", "student_id", "from", "to"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    from_date: Mapped[date] = mapped_column("from", Date)
    to_date: Mapped[date] = mapped_column("to", Date)
    file_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class SickLeaveLesson(Base):
    """Уникальная связь справки с занятием журнала."""

    __tablename__ = "sick_leave_lesson"
    __table_args__ = (
        Index("ix_sick_leave_lesson_lesson_id", "lesson_id"),
        {"schema": "app"},
    )

    sick_leave_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.sick_leave.id"), primary_key=True)
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.lesson.id"), primary_key=True)
