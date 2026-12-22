"""Локальные проекции учебного плана, зачётки и пересдач."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

JOURNAL_PROJECTION_SOURCE = "journal"


class GradebookProjection(Base):
    """Внешняя идентичность и время чтения согласованного снимка источника."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TranscriptSnapshot(GradebookProjection):
    """Данные зачётной книжки и полного назначенного плана студента."""

    __tablename__ = "transcript_snapshot"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_transcript_snapshot_source"),
        UniqueConstraint("student_id", name="uq_transcript_snapshot_student"),
        CheckConstraint(
            "plan_disciplines IS NULL OR source_plan_id IS NOT NULL", name="ck_transcript_snapshot_plan"
        ),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.journal_student.id"))
    book_number: Mapped[str | None] = mapped_column(String(128))
    source_plan_id: Mapped[str | None] = mapped_column(String(64))
    progress_revision: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    plan_disciplines: Mapped[dict[str, list[str]] | None] = mapped_column(
        JSONB(none_as_null=True).with_variant(JSON(none_as_null=True), "sqlite")
    )


class GradebookJournalPlan(Base):
    """Состав плана из карты журнала с независимым происхождением и временем."""

    __tablename__ = "gradebook_journal_plan"

    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("education.journal_student.id"), primary_key=True
    )
    source_plan_id: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    plan_disciplines: Mapped[dict[str, list[str]] | None] = mapped_column(
        JSONB(none_as_null=True).with_variant(JSON(none_as_null=True), "sqlite")
    )
    progress_revision: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class GradebookEntry(GradebookProjection):
    """Итог по одному элементу аттестации с происхождением из ведомости."""

    __tablename__ = "gradebook_entry"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_gradebook_entry_source"),
        Index("ix_gradebook_entry_student_semester", "student_id", "semester", "discipline_id"),
        CheckConstraint(
            "semester > 0 AND (course IS NULL OR course > 0) AND "
            "(hours IS NULL OR hours >= 0) AND (credits IS NULL OR credits >= 0)",
            name="ck_gradebook_entry_academic_fields",
        ),
        CheckConstraint(
            "(publication_state = 'published' AND result_value IS NOT NULL AND "
            "source_result_id IS NOT NULL AND source_statement_id IS NOT NULL AND "
            "source_statement_closed_at IS NOT NULL) OR "
            "(publication_state IN ('pending', 'correcting') AND result_value IS NULL AND "
            "result_positive IS NULL AND result_date IS NULL)",
            name="ck_gradebook_entry_publication",
        ),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.journal_student.id"))
    offering_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("education.offering.id"))
    discipline_id: Mapped[str] = mapped_column(String(64))
    discipline_name: Mapped[str] = mapped_column(String)
    plan_attestation_id: Mapped[str | None] = mapped_column(String(64))
    semester: Mapped[int]
    course: Mapped[int | None]
    control_form: Mapped[str | None] = mapped_column(String)
    hours: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    credits: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    teachers: Mapped[list[str]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    publication_state: Mapped[str] = mapped_column(String(16))
    result_value: Mapped[str | None] = mapped_column(String)
    result_positive: Mapped[bool | None] = mapped_column(Boolean)
    result_date: Mapped[date | None] = mapped_column(Date)
    source_result_id: Mapped[str | None] = mapped_column(String(64))
    source_statement_id: Mapped[str | None] = mapped_column(String(64))
    source_statement_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RetakeHistory(GradebookProjection):
    """Попытка из исходной ведомости и независимое локальное состояние."""

    __tablename__ = "retake_history"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_retake_history_source"),
        Index("ix_retake_history_gradebook_entry", "gradebook_entry_id"),
        CheckConstraint("attempt_number > 0", name="ck_retake_history_attempt_number"),
        CheckConstraint(
            "source_state IN ('scheduled', 'in_progress', 'passed', 'failed') AND "
            "(source_state NOT IN ('passed', 'failed') OR source_statement_closed_at IS NOT NULL)",
            name="ck_retake_history_source_state",
        ),
        CheckConstraint(
            "local_state IN ('scheduled', 'in_progress', 'passed', 'failed')",
            name="ck_retake_history_local_state",
        ),
        CheckConstraint(
            "result_value IS NULL OR "
            "(source_result_id IS NOT NULL AND source_statement_closed_at IS NOT NULL)",
            name="ck_retake_history_result",
        ),
    )

    gradebook_entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("education.gradebook_entry.id"))
    attempt_number: Mapped[int | None]
    scheduled_date: Mapped[date | None] = mapped_column(Date)
    source_statement_id: Mapped[str] = mapped_column(String(64))
    source_statement_status: Mapped[str] = mapped_column(String(32))
    result_positive: Mapped[bool | None] = mapped_column(Boolean)
    source_statement_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_result_id: Mapped[str | None] = mapped_column(String(64))
    result_value: Mapped[str | None] = mapped_column(String)
    source_state: Mapped[str | None] = mapped_column(String(16))
    local_state: Mapped[str | None] = mapped_column(String(16))
