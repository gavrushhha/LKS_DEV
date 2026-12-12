"""Локальные проекции учебного плана, зачётки и пересдач."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261213_01"
down_revision = "20261212_01"
branch_labels = None
depends_on = None


def _projection_columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("external_id", sa.String(64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )


def upgrade() -> None:
    """Создать учебные проекции и индексы чтения."""
    op.create_table(
        "transcript_snapshot",
        *_projection_columns(),
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("education.journal_student.id"), nullable=False),
        sa.Column("book_number", sa.String(128)),
        sa.Column("source_plan_id", sa.String(64)),
        sa.Column(
            "plan_disciplines",
            postgresql.JSONB(none_as_null=True).with_variant(sa.JSON(none_as_null=True), "sqlite"),
        ),
        sa.UniqueConstraint("source", "external_id", name="uq_transcript_snapshot_source"),
        sa.UniqueConstraint("student_id", name="uq_transcript_snapshot_student"),
        sa.CheckConstraint(
            "plan_disciplines IS NULL OR source_plan_id IS NOT NULL", name="ck_transcript_snapshot_plan"
        ),
        schema="education",
    )
    op.create_table(
        "gradebook_entry",
        *_projection_columns(),
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("education.journal_student.id"), nullable=False),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id")),
        sa.Column("discipline_id", sa.String(64), nullable=False),
        sa.Column("discipline_name", sa.String(), nullable=False),
        sa.Column("plan_attestation_id", sa.String(64)),
        sa.Column("semester", sa.Integer(), nullable=False),
        sa.Column("course", sa.Integer()),
        sa.Column("control_form", sa.String()),
        sa.Column("hours", sa.Numeric(10, 2)),
        sa.Column("credits", sa.Numeric(10, 2)),
        sa.Column("teachers", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("publication_state", sa.String(16), nullable=False),
        sa.Column("result_value", sa.String()),
        sa.Column("result_positive", sa.Boolean()),
        sa.Column("result_date", sa.Date()),
        sa.Column("source_result_id", sa.String(64)),
        sa.Column("source_statement_id", sa.String(64)),
        sa.Column("source_statement_closed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("source", "external_id", name="uq_gradebook_entry_source"),
        sa.CheckConstraint(
            "semester > 0 AND (course IS NULL OR course > 0) AND "
            "(hours IS NULL OR hours >= 0) AND (credits IS NULL OR credits >= 0)",
            name="ck_gradebook_entry_academic_fields",
        ),
        sa.CheckConstraint(
            "(publication_state = 'published' AND result_value IS NOT NULL AND "
            "source_result_id IS NOT NULL AND source_statement_id IS NOT NULL AND "
            "source_statement_closed_at IS NOT NULL) OR "
            "(publication_state IN ('pending', 'correcting') AND result_value IS NULL AND "
            "result_positive IS NULL AND result_date IS NULL)",
            name="ck_gradebook_entry_publication",
        ),
        schema="education",
    )
    op.create_index(
        "ix_gradebook_entry_student_semester",
        "gradebook_entry",
        ["student_id", "semester", "discipline_id"],
        schema="education",
    )
    op.create_table(
        "retake_history",
        *_projection_columns(),
        sa.Column(
            "gradebook_entry_id", sa.Uuid(), sa.ForeignKey("education.gradebook_entry.id"), nullable=False
        ),
        sa.Column("attempt_number", sa.Integer()),
        sa.Column("scheduled_date", sa.Date()),
        sa.Column("source_statement_id", sa.String(64), nullable=False),
        sa.Column("source_statement_status", sa.String(32), nullable=False),
        sa.Column("source_statement_closed_at", sa.DateTime(timezone=True)),
        sa.Column("source_result_id", sa.String(64)),
        sa.Column("result_value", sa.String()),
        sa.Column("source_state", sa.String(16)),
        sa.Column("local_state", sa.String(16)),
        sa.UniqueConstraint("source", "external_id", name="uq_retake_history_source"),
        sa.CheckConstraint("attempt_number > 0", name="ck_retake_history_attempt_number"),
        sa.CheckConstraint(
            "source_state IN ('scheduled', 'in_progress', 'passed', 'failed') AND "
            "(source_state NOT IN ('passed', 'failed') OR source_statement_closed_at IS NOT NULL)",
            name="ck_retake_history_source_state",
        ),
        sa.CheckConstraint(
            "local_state IN ('scheduled', 'in_progress', 'passed', 'failed')",
            name="ck_retake_history_local_state",
        ),
        sa.CheckConstraint(
            "result_value IS NULL OR "
            "(source_result_id IS NOT NULL AND source_statement_closed_at IS NOT NULL)",
            name="ck_retake_history_result",
        ),
        schema="education",
    )
    op.create_index(
        "ix_retake_history_gradebook_entry",
        "retake_history",
        ["gradebook_entry_id"],
        schema="education",
    )


def downgrade() -> None:
    """Удалить проекции в порядке зависимостей."""
    op.drop_table("retake_history", schema="education")
    op.drop_table("gradebook_entry", schema="education")
    op.drop_table("transcript_snapshot", schema="education")
