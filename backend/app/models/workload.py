"""Согласованный снимок плана и завершённых занятий преподавателя."""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WorkloadPlan(Base):
    """Строки плана и условия назначений для одной реализации дисциплины."""

    __tablename__ = "workload_plan"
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
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))


class WorkloadFact(Base):
    """Завершённое событие расписания с длительностью в академических часах."""

    __tablename__ = "workload_fact"
    __table_args__ = (
        CheckConstraint("hours > 0", name="ck_workload_hours"),
        {"schema": "app"},
    )

    offering_id: Mapped[UUID] = mapped_column(
        ForeignKey("app.workload_plan.offering_id", ondelete="CASCADE"), primary_key=True
    )
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    lesson_date: Mapped[date]
    hours: Mapped[int] = mapped_column(Integer)
