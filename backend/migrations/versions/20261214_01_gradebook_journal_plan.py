"""Независимое происхождение подтверждённого плана из журнала."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261214_01"
down_revision = "20261213_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить снимок плана журнала без изменения реквизитов исходной зачётки."""
    op.create_table(
        "gradebook_journal_plan",
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("education.journal_student.id"), primary_key=True),
        sa.Column("source_plan_id", sa.String(64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "plan_disciplines",
            postgresql.JSONB(none_as_null=True).with_variant(sa.JSON(none_as_null=True), "sqlite"),
        ),
        sa.Column("progress_revision", sa.Uuid()),
        schema="education",
    )


def downgrade() -> None:
    """Удалить отдельную проекцию плана журнала."""
    op.drop_table("gradebook_journal_plan", schema="education")
