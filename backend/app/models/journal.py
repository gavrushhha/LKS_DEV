"""Модели журнала, ведомостей и аудита в базе ЛКС."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.grading_scale import GradingScale


class JournalStudent(Base):
    """Локальная проекция справочника студентов и их текущих академических групп."""

    __tablename__ = "journal_student"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    group_id: Mapped[str | None] = mapped_column(String(64), index=True)


class StudentRosterLink(Base):
    """Постоянная связь студента журнала с исходной студенческой ролью."""

    __tablename__ = "student_roster_link"
    __table_args__ = {"schema": "app"}

    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("education.journal_student.id"), primary_key=True
    )
    source_id: Mapped[int] = mapped_column(BigInteger, unique=True)


class Offering(Base):
    """Дисциплина преподавателя в учебном периоде."""

    __tablename__ = "offering"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    curriculum_unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    teacher_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    group_id: Mapped[str] = mapped_column(String(64), ForeignKey("education.schedule_group.source_id"))
    period_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    grading_scale_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey(GradingScale.id))


class Lesson(Base):
    """Занятие журнала, при наличии связанное с записью расписания."""

    __tablename__ = "lesson"
    __table_args__ = (
        UniqueConstraint("id", "offering_id", name="uq_lesson_id_offering"),
        Index("ix_lesson_offering_date_pair", "offering_id", "date", "pair_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    offering_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.offering.id"))
    schedule_entry_external_id: Mapped[str | None] = mapped_column(String(64))
    date: Mapped[date] = mapped_column(Date)
    pair_number: Mapped[int] = mapped_column(Integer)
    lesson_type: Mapped[str] = mapped_column(String(32))
    topic: Mapped[str | None] = mapped_column(String(500))
    homework: Mapped[str | None] = mapped_column(String(5000))
    extra: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class Grade(Base):
    """Оценка студента по дисциплине и, при наличии, занятию."""

    __tablename__ = "grade"
    __table_args__ = (
        ForeignKeyConstraint(
            ["lesson_id", "offering_id"],
            ["education.lesson.id", "education.lesson.offering_id"],
            name="fk_grade_lesson_offering",
        ),
        Index(
            "uq_grade_with_lesson",
            "offering_id",
            "student_id",
            "lesson_id",
            "grade_type",
            unique=True,
            postgresql_where=text("lesson_id IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("lesson_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_grade_without_lesson",
            "offering_id",
            "student_id",
            "grade_type",
            unique=True,
            postgresql_where=text("lesson_id IS NULL AND deleted_at IS NULL"),
            sqlite_where=text("lesson_id IS NULL AND deleted_at IS NULL"),
        ),
        Index("ix_grade_offering_student", "offering_id", "student_id"),
        Index("ix_grade_offering_lesson", "offering_id", "lesson_id"),
        Index("ix_grade_offering_grade_type", "offering_id", "grade_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    offering_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.offering.id"))
    lesson_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    student_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    value: Mapped[str] = mapped_column(String(10))
    grade_type: Mapped[str] = mapped_column(String(32))
    weight: Mapped[Decimal] = mapped_column(Numeric(4, 2), default=Decimal("1"), server_default="1")
    comment: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Attendance(Base):
    """Отметка посещаемости студента на занятии."""

    __tablename__ = "attendance"
    __table_args__ = (
        Index(
            "uq_attendance_active",
            "lesson_id",
            "student_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.lesson.id"))
    student_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(32))
    absence_valid: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Statement(Base):
    """Локальное представление электронной мастер-ведомости."""

    __tablename__ = "statement"
    __table_args__ = (
        Index("ix_statement_offering_period_version", "offering_id", "period_id", "version"),
        Index("uq_statement_source_guid", "source_guid", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    offering_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.offering.id"))
    period_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(64))
    rows: Mapped[list[dict[str, object]]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    pdf_file_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_guid: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_identity_hash: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str | None] = mapped_column(String(32))
    source_status: Mapped[str | None] = mapped_column(String(64))
    workflow_state: Mapped[str | None] = mapped_column(String(32))
    workflow_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    local_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    pending_workflow_action: Mapped[str | None] = mapped_column(String(32))
    period_generation: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    number: Mapped[str | None] = mapped_column(String(128))
    discipline: Mapped[str | None] = mapped_column(String(500))
    period: Mapped[str | None] = mapped_column(String(500))
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    signed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    signature_stub: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    source_signature_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    template_id: Mapped[str | None] = mapped_column(String(128))
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    formed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditRecord(Base):
    """История изменения сущности журнала."""

    __tablename__ = "audit_record"
    __table_args__ = (Index("ix_audit_record_entity_created_at", "entity", "entity_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    entity: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    before: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True).with_variant(JSON(none_as_null=True), "sqlite")
    )
    after: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True).with_variant(JSON(none_as_null=True), "sqlite")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BulkRequestRecordBase(Base):
    """Общие поля результатов идемпотентных операций журнала."""

    __abstract__ = True

    key: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    offering_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True).with_variant(JSON(none_as_null=True), "sqlite")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BulkRequestRecord(BulkRequestRecordBase):
    """Прежнее хранилище идемпотентных запросов оценок Т8."""

    __tablename__ = "bulk_request"
    __table_args__ = (Index("ix_education_bulk_request_expires_at", "expires_at"),)


class AttendanceBulkRequestRecord(BulkRequestRecordBase):
    """Отдельная область идемпотентных запросов посещаемости Т9."""

    __tablename__ = "attendance_bulk_request"
