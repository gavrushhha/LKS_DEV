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
        sa.Column("source_payload", postgresql.JSONB().with_variant(sa.JSON(), "sqlite")),
        sa.Column("source_imported_at", sa.DateTime(timezone=True)),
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
    op.create_table(
        "grading_attendance_basis",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("education.journal_student.id"), primary_key=True),
        sa.Column("lesson_id", sa.Uuid(), sa.ForeignKey("education.lesson.id"), primary_key=True),
        sa.Column("source_journal_guid", sa.Uuid()),
        sa.Column("source_event_guid", sa.Uuid()),
        sa.Column("is_class", sa.Boolean()),
        sa.Column("required", sa.Boolean()),
        sa.Column("cancelled", sa.Boolean()),
        sa.Column("completed", sa.Boolean()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("revision", sa.String(64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provenance", sa.String(32), nullable=False),
        sa.Column("confirmed_by", sa.Uuid(), nullable=False),
        schema="education",
    )
    op.create_table(
        "grading_scale_version",
        sa.Column("scale_id", sa.Uuid(), sa.ForeignKey("education.grading_scale.id"), primary_key=True),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("family_id", "version", name="uq_grading_scale_family_version"),
        schema="education",
    )
    op.create_table(
        "offering_grading_revision",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("scale_id", sa.Uuid(), sa.ForeignKey("education.grading_scale.id"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("payload", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("source_revision", sa.String(64), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("edited_by", sa.Uuid(), nullable=False),
        sa.Column("approved_by", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(2000)),
        sa.UniqueConstraint("offering_id", "version", name="uq_offering_grading_revision"),
        schema="education",
    )
    op.create_table(
        "offering_grading_binding",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("active_revision_id", sa.Uuid(), sa.ForeignKey("education.offering_grading_revision.id")),
        schema="education",
    )
    op.create_table(
        "applied_grading_scale_history",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("scale_id", sa.Uuid(), sa.ForeignKey("education.grading_scale.id"), primary_key=True),
        sa.Column("origin", sa.String(32), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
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
    op.drop_table("applied_grading_scale_history", schema="education")
    op.drop_table("offering_grading_binding", schema="education")
    op.drop_table("offering_grading_revision", schema="education")
    op.drop_table("grading_scale_version", schema="education")
    op.drop_table("grading_attendance_basis", schema="education")
    op.drop_table("grading_student_source", schema="education")
    op.drop_table("grading_rule_snapshot", schema="education")
