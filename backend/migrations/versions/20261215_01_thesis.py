"""Работы студентов, версии файлов и рецензии."""

import sqlalchemy as sa
from alembic import op

revision = "20261215_01"
down_revision = "20261214_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы работ и ограничения целостности."""
    if op.get_context().dialect.name != "sqlite":
        op.execute(sa.schema.CreateSchema("app", if_not_exists=True))
    op.create_table(
        "thesis_work",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("supervisor_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("admitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_version_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint("type IN ('course', 'vkr')", name="ck_thesis_work_type"),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'in_review', 'rework', 'approved', "
            "'admitted', 'defended', 'rejected')",
            name="ck_thesis_work_status",
        ),
        schema="app",
    )
    op.create_index("ix_thesis_work_student_status", "thesis_work", ["student_id", "status"], schema="app")
    op.create_index(
        "ix_thesis_work_supervisor_status", "thesis_work", ["supervisor_id", "status"], schema="app"
    )
    op.create_table(
        "thesis_version",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("work_id", sa.Uuid(), sa.ForeignKey("app.thesis_work.id"), nullable=False),
        sa.Column("n", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("work_id", "n", name="uq_thesis_version_work_n"),
        sa.CheckConstraint("n > 0", name="ck_thesis_version_number_positive"),
        schema="app",
    )
    op.create_table(
        "thesis_review",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("version_id", sa.Uuid(), sa.ForeignKey("app.thesis_version.id"), nullable=False),
        sa.Column("author_id", sa.Uuid(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.CheckConstraint("decision IN ('approve', 'rework', 'reject')", name="ck_thesis_review_decision"),
        schema="app",
    )
    op.create_index("ix_thesis_review_version_id", "thesis_review", ["version_id"], schema="app")


def downgrade() -> None:
    """Удалить таблицы работ, сохранив общую схему app."""
    op.drop_table("thesis_review", schema="app")
    op.drop_table("thesis_version", schema="app")
    op.drop_table("thesis_work", schema="app")
