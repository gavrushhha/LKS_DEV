"""Индивидуальные учебные планы, выборы, назначения и прогресс."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261219_01"
down_revision = "20261218_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы учебных планов и траекторий."""
    snapshot_json = JSONB().with_variant(sa.JSON(), "sqlite")
    op.create_table(
        "individual_plan",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("program_id", sa.Uuid(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("source_plan_id", sa.String(128), nullable=False),
        sa.Column("source_revision", sa.String(128), nullable=False),
        sa.Column("source_updated_at", sa.DateTime(timezone=True)),
        sa.Column("max_hours", sa.Integer(), nullable=False),
        sa.Column("max_credits", sa.Numeric(8, 2), nullable=False),
        sa.Column("elective_rules", snapshot_json, nullable=False),
        sa.Column("electives_open_at", sa.DateTime(timezone=True)),
        sa.Column("electives_close_at", sa.DateTime(timezone=True)),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("id", "student_id", name="uq_individual_plan_id_student"),
        sa.CheckConstraint("year BETWEEN 1900 AND 9999", name="ck_individual_plan_year"),
        sa.CheckConstraint("max_hours >= 0 AND max_credits >= 0", name="ck_individual_plan_limits"),
        sa.CheckConstraint(
            "(electives_open_at IS NULL AND electives_close_at IS NULL) OR "
            "(electives_open_at IS NOT NULL AND electives_close_at IS NOT NULL "
            "AND electives_open_at < electives_close_at)",
            name="ck_individual_plan_elective_window",
        ),
        schema="app",
    )
    op.create_index(
        "uq_individual_plan_active_student_year",
        "individual_plan",
        ["student_id", "year"],
        unique=True,
        postgresql_where=sa.text("retired_at IS NULL"),
        sqlite_where=sa.text("retired_at IS NULL"),
        schema="app",
    )
    op.create_table(
        "plan_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_id", sa.Uuid(), sa.ForeignKey("app.individual_plan.id"), nullable=False),
        sa.Column("source_item_id", sa.String(128), nullable=False),
        sa.Column(
            "discipline_id",
            sa.String(64),
            sa.ForeignKey("education.schedule_discipline.source_id"),
            nullable=False,
        ),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("hours", sa.Integer(), nullable=False),
        sa.Column("credits", sa.Numeric(8, 2), nullable=False),
        sa.Column("elective_group", sa.String(128)),
        sa.Column("topics", snapshot_json, nullable=False),
        sa.Column("earned", sa.Boolean()),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id")),
        sa.UniqueConstraint("plan_id", "source_item_id", name="uq_plan_item_source"),
        sa.UniqueConstraint("plan_id", "id", name="uq_plan_item_plan_id"),
        sa.CheckConstraint("hours >= 0 AND credits >= 0", name="ck_plan_item_load"),
        schema="app",
    )
    op.create_table(
        "elective_choice",
        sa.Column("plan_id", sa.Uuid(), primary_key=True),
        sa.Column("plan_item_id", sa.Uuid(), primary_key=True),
        sa.ForeignKeyConstraint(["plan_id", "plan_item_id"], ["app.plan_item.plan_id", "app.plan_item.id"]),
        schema="app",
    )
    op.create_table(
        "trajectory_assignment",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("plan_item_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("teacher_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("payload", snapshot_json, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["plan_id", "plan_item_id"], ["app.plan_item.plan_id", "app.plan_item.id"]),
        sa.ForeignKeyConstraint(
            ["plan_id", "student_id"],
            ["app.individual_plan.id", "app.individual_plan.student_id"],
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'proposed', 'accepted', 'rejected', 'active', 'closed')",
            name="ck_trajectory_assignment_status",
        ),
        schema="app",
    )
    op.create_index(
        "ix_trajectory_assignment_teacher_student",
        "trajectory_assignment",
        ["teacher_id", "student_id"],
        schema="app",
    )
    op.create_index("ix_trajectory_assignment_plan", "trajectory_assignment", ["plan_id"], schema="app")
    op.create_table(
        "topic_progress",
        sa.Column("plan_item_id", sa.Uuid(), sa.ForeignKey("app.plan_item.id"), primary_key=True),
        sa.Column("topic_id", sa.String(128), primary_key=True),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=False),
        schema="app",
    )
    op.create_table(
        "trajectory_transition",
        sa.Column(
            "assignment_id", sa.Uuid(), sa.ForeignKey("app.trajectory_assignment.id"), primary_key=True
        ),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(16)),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("comment", sa.String(1000)),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("sequence > 0", name="ck_trajectory_transition_sequence"),
        schema="app",
    )


def downgrade() -> None:
    """Удалить только таблицы учебных планов и траекторий."""
    op.drop_table("trajectory_transition", schema="app")
    op.drop_table("topic_progress", schema="app")
    op.drop_table("trajectory_assignment", schema="app")
    op.drop_table("elective_choice", schema="app")
    op.drop_table("plan_item", schema="app")
    op.drop_table("individual_plan", schema="app")
