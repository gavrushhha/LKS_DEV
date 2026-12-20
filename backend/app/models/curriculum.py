"""Локальные учебные планы, выборы, назначения и прогресс."""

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
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class IndividualPlan(Base):
    """Индивидуальный план студента на учебный год из подтверждённого источника."""

    __tablename__ = "individual_plan"
    __table_args__ = (
        Index(
            "uq_individual_plan_active_student_year",
            "student_id",
            "year",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
            sqlite_where=text("retired_at IS NULL"),
        ),
        UniqueConstraint("id", "student_id", name="uq_individual_plan_id_student"),
        CheckConstraint("year BETWEEN 1900 AND 9999", name="ck_individual_plan_year"),
        CheckConstraint("source_kind IN ('view', 'native')", name="ck_individual_plan_source_kind"),
        CheckConstraint("max_hours >= 0 AND max_credits >= 0", name="ck_individual_plan_limits"),
        CheckConstraint(
            "(electives_open_at IS NULL AND electives_close_at IS NULL) OR "
            "(electives_open_at IS NOT NULL AND electives_close_at IS NOT NULL "
            "AND electives_open_at < electives_close_at)",
            name="ck_individual_plan_elective_window",
        ),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    student_id: Mapped[UUID] = mapped_column(Uuid)
    program_id: Mapped[UUID] = mapped_column(Uuid)
    year: Mapped[int] = mapped_column(Integer)
    source_plan_id: Mapped[str] = mapped_column(String(128))
    source_revision: Mapped[str] = mapped_column(String(128))
    source_kind: Mapped[str] = mapped_column(String(16), default="view", server_default="view")
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_hours: Mapped[int] = mapped_column(Integer)
    max_credits: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    elective_rules: Mapped[dict[str, dict[str, int]]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    electives_open_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    electives_close_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PlanItem(Base):
    """Дисциплина, практика, НИР, аттестация или факультатив в снимке плана."""

    __tablename__ = "plan_item"
    __table_args__ = (
        UniqueConstraint("plan_id", "source_item_id", name="uq_plan_item_source"),
        UniqueConstraint("plan_id", "id", name="uq_plan_item_plan_id"),
        CheckConstraint("hours >= 0 AND credits >= 0", name="ck_plan_item_load"),
        CheckConstraint(
            "(kind IN ('discipline', 'facultative') AND discipline_id IS NOT NULL "
            "AND source_registry_id IS NULL) "
            "OR (kind IN ('practice', 'research', 'attestation') AND discipline_id IS NULL "
            "AND source_registry_id IS NOT NULL AND offering_id IS NULL)",
            name="ck_plan_item_registry",
        ),
        CheckConstraint(
            "(elective_group IS NULL OR kind = 'discipline') AND "
            "(elective_option IS NULL OR elective_group IS NOT NULL)",
            name="ck_plan_item_elective_option",
        ),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(ForeignKey("app.individual_plan.id"))
    source_item_id: Mapped[str] = mapped_column(String(128))
    discipline_id: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16), default="discipline", server_default="discipline")
    source_registry_id: Mapped[str | None] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(500))
    hours: Mapped[int] = mapped_column(Integer)
    credits: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    elective_group: Mapped[str | None] = mapped_column(String(128))
    elective_option: Mapped[str | None] = mapped_column(String(128))
    topics: Mapped[dict[str, str]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    earned: Mapped[bool | None]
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
    """Назначение преподавателя для студента и элемента его учебного плана."""

    __tablename__ = "trajectory_assignment"
    __table_args__ = (
        ForeignKeyConstraint(["plan_id", "plan_item_id"], ["app.plan_item.plan_id", "app.plan_item.id"]),
        ForeignKeyConstraint(
            ["plan_id", "student_id"],
            ["app.individual_plan.id", "app.individual_plan.student_id"],
        ),
        CheckConstraint(
            "status IN ('draft', 'proposed', 'accepted', 'rejected', 'active', 'closed')",
            name="ck_trajectory_assignment_status",
        ),
        Index("ix_trajectory_assignment_teacher_student", "teacher_id", "student_id"),
        Index("ix_trajectory_assignment_plan", "plan_id"),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(Uuid)
    plan_item_id: Mapped[UUID] = mapped_column(Uuid)
    student_id: Mapped[UUID] = mapped_column(Uuid)
    teacher_id: Mapped[UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TopicProgress(Base):
    """Отметка студента о выполнении темы выбранного элемента плана."""

    __tablename__ = "topic_progress"
    __table_args__ = {"schema": "app"}

    plan_item_id: Mapped[UUID] = mapped_column(ForeignKey("app.plan_item.id"), primary_key=True)
    topic_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    done_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TrajectoryTransition(Base):
    """Неизменяемая история решений по назначению."""

    __tablename__ = "trajectory_transition"
    __table_args__ = (
        CheckConstraint("sequence > 0", name="ck_trajectory_transition_sequence"),
        {"schema": "app"},
    )

    assignment_id: Mapped[UUID] = mapped_column(ForeignKey("app.trajectory_assignment.id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[UUID] = mapped_column(Uuid)
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    comment: Mapped[str | None] = mapped_column(String(1000))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
