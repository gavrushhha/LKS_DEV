"""Согласованный снимок плана и завершённых занятий преподавателя."""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WorkloadSnapshot(Base):
    """Строки плана и условия назначений для одной реализации дисциплины."""

    __tablename__ = "workload_snapshot"
    __table_args__ = (
        Index("ix_workload_period_teacher", "period_id", "teacher_id"),
        CheckConstraint("date_from <= date_to", name="ck_workload_period"),
        {"schema": "app"},
    )

    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    # Смена назначения не должна передать прежние суммы другому преподавателю.
    binding_revision: Mapped[int] = mapped_column(BigInteger)
    teacher_id: Mapped[UUID]
    period_id: Mapped[UUID]
    curriculum_unit_id: Mapped[UUID]
    group_id: Mapped[str] = mapped_column(String(64))
    date_from: Mapped[date]
    date_to: Mapped[date]
    as_of: Mapped[datetime] = mapped_column("last_sync_at", DateTime(timezone=True))
    cursor: Mapped[int] = mapped_column(BigInteger)
    details: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))


class WorkloadPlan(Base):
    """Строка внешнего плана, общая для всех групп потока."""

    __tablename__ = "workload_plan"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_workload_plan_source"),
        Index("ix_workload_plan_teacher_period", "teacher_id", "period_id"),
        {"schema": "app"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    teacher_id: Mapped[UUID]
    period_id: Mapped[UUID]
    discipline_offering_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("education.offering.id", ondelete="SET NULL")
    )
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(64))
    work_type: Mapped[str] = mapped_column(String(255))
    hours_plan: Mapped[Decimal] = mapped_column(Numeric(22, 2))
    rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    extras: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))


class WorkloadFact(Base):
    """Завершённое событие расписания с длительностью в академических часах."""

    __tablename__ = "workload_fact"
    __table_args__ = (
        CheckConstraint("hours_fact > 0", name="ck_workload_hours"),
        CheckConstraint("source IN ('schedule', 'journal', 'manual')", name="ck_workload_source"),
        Index("ix_workload_fact_teacher_period", "teacher_id", "period_id"),
        {"schema": "app"},
    )

    offering_id: Mapped[UUID] = mapped_column(
        ForeignKey("app.workload_snapshot.offering_id", ondelete="CASCADE"), primary_key=True
    )
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    lesson_date: Mapped[date]
    hours: Mapped[int] = mapped_column("hours_fact", Integer)
    teacher_id: Mapped[UUID]
    period_id: Mapped[UUID]
    source: Mapped[str] = mapped_column(String(32))
    work_type: Mapped[str] = mapped_column(String(255))
