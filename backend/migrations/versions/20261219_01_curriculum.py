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
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("source_plan_id", sa.String(128), nullable=False),
        sa.Column("source_revision", sa.String(128), nullable=False),
        sa.Column("max_hours", sa.Integer(), nullable=False),
        sa.Column("max_credits", sa.Numeric(8, 2), nullable=False),
        sa.Column("elective_rules", snapshot_json, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("review_comment", sa.String(1000), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("student_id", "period_id", name="uq_individual_plan_student_period"),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'approved', 'returned')", name="ck_individual_plan_status"
        ),
        sa.CheckConstraint("max_hours >= 0 AND max_credits >= 0", name="ck_individual_plan_limits"),
        schema="app",
    )
    op.create_table(
        "plan_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_id", sa.Uuid(), sa.ForeignKey("app.individual_plan.id"), nullable=False),
        sa.Column("source_item_id", sa.String(128), nullable=False),
        sa.Column("discipline_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("hours", sa.Integer(), nullable=False),
        sa.Column("credits", sa.Numeric(8, 2), nullable=False),
        sa.Column("elective_group", sa.String(128), nullable=True),
        sa.Column("topics", snapshot_json, nullable=False),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=True),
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
        sa.Column("assigned_by", sa.Uuid(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="assigned"),
        sa.ForeignKeyConstraint(["plan_id", "plan_item_id"], ["app.plan_item.plan_id", "app.plan_item.id"]),
        sa.UniqueConstraint("plan_id", "plan_item_id", name="uq_trajectory_assignment_item"),
        sa.CheckConstraint(
            "status IN ('assigned', 'in_progress', 'completed')", name="ck_trajectory_assignment_status"
        ),
        schema="app",
    )
    op.create_index(
        "ix_trajectory_assignment_assigned_by", "trajectory_assignment", ["assigned_by"], schema="app"
    )
    op.create_table(
        "topic_progress",
        sa.Column(
            "assignment_id", sa.Uuid(), sa.ForeignKey("app.trajectory_assignment.id"), primary_key=True
        ),
        sa.Column("topic_id", sa.String(128), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("updated_by", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'in_progress', 'completed')", name="ck_topic_progress_status"
        ),
        schema="app",
    )


def downgrade() -> None:
    """Удалить только таблицы учебных планов и траекторий."""
    op.drop_table("topic_progress", schema="app")
    op.drop_table("trajectory_assignment", schema="app")
    op.drop_table("elective_choice", schema="app")
    op.drop_table("plan_item", schema="app")
    op.drop_table("individual_plan", schema="app")
