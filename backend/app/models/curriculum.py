"""Локальные снимки учебных планов, выборы, назначения и прогресс."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class IndividualPlan(Base):
    """Индивидуальный план студента на период с зафиксированной версией источника."""

    __tablename__ = "individual_plan"
    __table_args__ = (
        UniqueConstraint("student_id", "period_id", name="uq_individual_plan_student_period"),
        CheckConstraint(
            "status IN ('draft', 'submitted', 'approved', 'returned')", name="ck_individual_plan_status"
        ),
        CheckConstraint("max_hours >= 0 AND max_credits >= 0", name="ck_individual_plan_limits"),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    student_id: Mapped[UUID] = mapped_column(Uuid)
    period_id: Mapped[UUID] = mapped_column(Uuid)
    source_plan_id: Mapped[str] = mapped_column(String(128))
    source_revision: Mapped[str] = mapped_column(String(128))
    max_hours: Mapped[int] = mapped_column(Integer)
    max_credits: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    elective_rules: Mapped[dict[str, dict[str, int]]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    review_comment: Mapped[str | None] = mapped_column(String(1000))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PlanItem(Base):
    """Обязательная дисциплина или вариант электива в снимке учебного плана."""

    __tablename__ = "plan_item"
    __table_args__ = (
        UniqueConstraint("plan_id", "source_item_id", name="uq_plan_item_source"),
        UniqueConstraint("plan_id", "id", name="uq_plan_item_plan_id"),
        CheckConstraint("hours >= 0 AND credits >= 0", name="ck_plan_item_load"),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(ForeignKey("app.individual_plan.id"))
    source_item_id: Mapped[str] = mapped_column(String(128))
    discipline_id: Mapped[UUID] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(String(500))
    hours: Mapped[int] = mapped_column(Integer)
    credits: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    elective_group: Mapped[str | None] = mapped_column(String(128))
    topics: Mapped[dict[str, str]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    offering_id: Mapped[UUID | None] = mapped_column(ForeignKey("education.offering.id"))


class ElectiveChoice(Base):
    """Выбранный из собственного плана вариант электива."""

    __tablename__ = "elective_choice"
    __table_args__ = (
        ForeignKeyConstraint(["plan_id", "plan_item_id"], ["app.plan_item.plan_id", "app.plan_item.id"]),
        {"schema": "app"},
    )

    plan_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    plan_item_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)


class TrajectoryAssignment(Base):
    """Назначение студенту тем из элемента согласованного учебного плана."""

    __tablename__ = "trajectory_assignment"
    __table_args__ = (
        ForeignKeyConstraint(["plan_id", "plan_item_id"], ["app.plan_item.plan_id", "app.plan_item.id"]),
        UniqueConstraint("plan_id", "plan_item_id", name="uq_trajectory_assignment_item"),
        CheckConstraint(
            "status IN ('assigned', 'in_progress', 'completed')", name="ck_trajectory_assignment_status"
        ),
        Index("ix_trajectory_assignment_assigned_by", "assigned_by"),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(Uuid)
    plan_item_id: Mapped[UUID] = mapped_column(Uuid)
    assigned_by: Mapped[UUID] = mapped_column(Uuid)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="assigned", server_default="assigned")


class TopicProgress(Base):
    """Текущее состояние темы закреплённого назначения."""

    __tablename__ = "topic_progress"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'in_progress', 'completed')", name="ck_topic_progress_status"),
        {"schema": "app"},
    )

    assignment_id: Mapped[UUID] = mapped_column(ForeignKey("app.trajectory_assignment.id"), primary_key=True)
    topic_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    updated_by: Mapped[UUID] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
