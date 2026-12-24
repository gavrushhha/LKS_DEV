"""План и завершённые занятия по реализациям дисциплин."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261224_workload"
down_revision = "20261224_courses_roster"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать локальный снимок учебной нагрузки."""
    op.create_table(
        "workload_plan",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("binding_revision", sa.BigInteger, nullable=False),
        sa.Column("teacher_id", sa.Uuid(), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("curriculum_unit_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.String(64), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("details", JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.CheckConstraint("date_from <= date_to", name="ck_workload_period"),
        schema="app",
    )
    op.create_table(
        "workload_fact",
        sa.Column(
            "offering_id",
            sa.Uuid(),
            sa.ForeignKey("app.workload_plan.offering_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column("lesson_date", sa.Date(), nullable=False),
        sa.Column("hours", sa.Integer(), nullable=False),
        sa.CheckConstraint("hours > 0", name="ck_workload_hours"),
        schema="app",
    )

    upgrade_bindings()


def upgrade_bindings() -> None:
    """Добавить версию назначения и индекс области нагрузки."""
    op.add_column(
        "discipline_offering",
        sa.Column("binding_revision", sa.BigInteger, nullable=False, server_default=sa.text("1")),
        schema="app" if op.get_bind().dialect.name == "postgresql" else None,
    )
    op.create_index("ix_workload_period_teacher", "workload_plan", ["period_id", "teacher_id"], schema="app")


def downgrade() -> None:
    """Удалить локальный снимок нагрузки без изменения дисциплин."""
    op.drop_table("workload_fact", schema="app")
    op.drop_table("workload_plan", schema="app")
    op.drop_column(
        "discipline_offering",
        "binding_revision",
        schema="app" if op.get_bind().dialect.name == "postgresql" else None,
    )
