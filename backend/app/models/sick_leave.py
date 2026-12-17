"""Справки о болезни, согласие студента и связи с занятиями."""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
)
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


class SickLeaveUpload(Base):
    """Ожидаемые параметры загрузки, назначенные сервером при создании справки."""

    __tablename__ = "sick_leave_upload"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_sick_leave_upload_size"),
        CheckConstraint(
            "media_type IN ('application/pdf', 'image/jpeg', 'image/png')", name="ck_sick_leave_upload_type"
        ),
        {"schema": "app"},
    )
    file_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    sick_leave_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.sick_leave.id"), unique=True)
    media_type: Mapped[str] = mapped_column(String(32))
    size_bytes: Mapped[int] = mapped_column(BigInteger)


class SickLeaveNotificationBatch(Base):
    """Надёжное задание подготовки уведомлений об отправленной справке."""

    __tablename__ = "sick_leave_notification_batch"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="ck_sick_leave_notification_attempts"),
        Index("ix_sick_leave_notification_pending", "planned_at", "next_attempt_at", "queued_at"),
        {"schema": "app"},
    )
    sick_leave_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.sick_leave.id"), primary_key=True)
    group_id: Mapped[str | None] = mapped_column(String(64))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    planned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error_code: Mapped[str | None] = mapped_column(String(64))


class SickLeaveNotification(Base):
    """Дедупликация уведомления по справке и адресату независимо от хранения outbox."""

    __tablename__ = "sick_leave_notification"
    __table_args__ = ({"schema": "app"},)
    sick_leave_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.sick_leave.id"), primary_key=True)
    recipient_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
