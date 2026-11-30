"""Создать таблицы журнала ЛКС после существующей миграции шкал.

Revision ID: 20261130_01
Revises: 7b44e6b809df
"""

import sqlalchemy as sa
from alembic import op

revision = "20261130_01"
down_revision = "7b44e6b809df"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы журнала, ведомостей и истории изменений."""
    op.create_table(
        "offering",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("curriculum_unit_id", sa.Uuid(), nullable=False),
        sa.Column("teacher_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("education.schedule_group.source_id"), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("grading_scale_id", sa.Uuid(), sa.ForeignKey("education.grading_scale.id")),
        schema="education",
    )
    op.create_table(
        "lesson",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
        sa.Column("schedule_entry_external_id", sa.String(64)),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("pair_number", sa.Integer(), nullable=False),
        sa.Column("lesson_type", sa.String(32), nullable=False),
        sa.Column("topic", sa.String(500)),
        sa.Column("homework", sa.String(5000)),
        sa.Column("extra", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema="education",
    )
    op.create_table(
        "grade",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
        sa.Column("lesson_id", sa.Uuid(), sa.ForeignKey("education.lesson.id")),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("value", sa.String(10), nullable=False),
        sa.Column("grade_type", sa.String(32), nullable=False),
        sa.Column("weight", sa.Numeric(4, 2), nullable=False, server_default="1"),
        sa.Column("comment", sa.String(500)),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        schema="education",
    )
    op.create_table(
        "attendance",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("lesson_id", sa.Uuid(), sa.ForeignKey("education.lesson.id"), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        schema="education",
    )
    op.create_table(
        "statement",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("rows", sa.JSON(), nullable=False),
        sa.Column("pdf_file_id", sa.Uuid()),
        sa.Column("formed_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        schema="education",
    )
    op.create_table(
        "audit_record",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("entity", sa.String(64), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("before", sa.JSON(none_as_null=True)),
        sa.Column("after", sa.JSON(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        schema="education",
    )


def downgrade() -> None:
    """Удалить таблицы журнала; существующую шкалу оценивания сохранить."""
    for table in ("audit_record", "statement", "attendance", "grade", "lesson", "offering"):
        op.drop_table(table, schema="education")
