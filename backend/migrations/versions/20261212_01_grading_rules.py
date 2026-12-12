"""Снимок выбранных правил БРС и уважительность причины отсутствия."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261212_01"
down_revision = "20261208_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить привязку правил без обратной отправки импортированных настроек."""
    op.create_table(
        "grading_rule_snapshot",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("source_journal_guid", sa.Uuid(), nullable=False),
        sa.Column("bound_period_id", sa.Uuid(), nullable=False),
        sa.Column("bound_curriculum_unit_id", sa.Uuid(), nullable=False),
        sa.Column("bound_group_id", sa.String(64), nullable=False),
        sa.Column("revision", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        schema="education",
    )
    op.create_table(
        "grading_student_source",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("education.journal_student.id"), primary_key=True),
        sa.Column("source_student_guid", sa.Uuid(), nullable=False),
        sa.Column("source_journal_guid", sa.Uuid(), nullable=False),
        sa.Column("source_group_id", sa.String(64), nullable=False),
        sa.Column("source_wpe_id", sa.String(64), nullable=False),
        sa.Column("source_wpe_guid", sa.Uuid(), nullable=False),
        schema="education",
    )
    op.add_column(
        "attendance",
        sa.Column("absence_valid", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema="education" if op.get_bind().dialect.name == "postgresql" else None,
    )


def downgrade() -> None:
    """Удалить снимок правил и дополнительную отметку причины отсутствия."""
    schema = "education" if op.get_bind().dialect.name == "postgresql" else None
    op.drop_column("attendance", "absence_valid", schema=schema)
    op.drop_table("grading_student_source", schema="education")
    op.drop_table("grading_rule_snapshot", schema="education")
