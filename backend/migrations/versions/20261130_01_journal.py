"""Создать таблицы, ограничения и индексы журнала ЛКС.

Revision ID: 20261130_01
Revises: 7b44e6b809df
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261130_01"
down_revision = "7b44e6b809df"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы журнала, ведомостей и истории изменений с индексами и ограничениями."""
    jsonb_type = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")
    nullable_jsonb_type = postgresql.JSONB(none_as_null=True).with_variant(
        sa.JSON(none_as_null=True), "sqlite"
    )

    op.create_table(
        "offering",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("curriculum_unit_id", sa.Uuid(), nullable=False),
        sa.Column("teacher_id", sa.Uuid(), nullable=False),
        sa.Column(
            "group_id", sa.String(64), sa.ForeignKey("education.schedule_group.source_id"), nullable=False
        ),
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
        sa.UniqueConstraint("id", "offering_id", name="uq_lesson_id_offering"),
        schema="education",
    )
    op.create_index(
        "ix_lesson_offering_date_pair",
        "lesson",
        ["offering_id", "date", "pair_number"],
        schema="education",
    )

    op.create_table(
        "grade",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
        sa.Column("lesson_id", sa.Uuid()),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("value", sa.String(10), nullable=False),
        sa.Column("grade_type", sa.String(32), nullable=False),
        sa.Column("weight", sa.Numeric(4, 2), nullable=False, server_default="1"),
        sa.Column("comment", sa.String(500)),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["lesson_id", "offering_id"],
            ["education.lesson.id", "education.lesson.offering_id"],
            name="fk_grade_lesson_offering",
        ),
        schema="education",
    )
    with_lesson = sa.text("lesson_id IS NOT NULL AND deleted_at IS NULL")
    without_lesson = sa.text("lesson_id IS NULL AND deleted_at IS NULL")
    op.create_index(
        "uq_grade_with_lesson",
        "grade",
        ["offering_id", "student_id", "lesson_id", "grade_type"],
        unique=True,
        schema="education",
        postgresql_where=with_lesson,
        sqlite_where=with_lesson,
    )
    op.create_index(
        "uq_grade_without_lesson",
        "grade",
        ["offering_id", "student_id", "grade_type"],
        unique=True,
        schema="education",
        postgresql_where=without_lesson,
        sqlite_where=without_lesson,
    )
    op.create_index("ix_grade_offering_student", "grade", ["offering_id", "student_id"], schema="education")
    op.create_index("ix_grade_offering_lesson", "grade", ["offering_id", "lesson_id"], schema="education")
    op.create_index(
        "ix_grade_offering_grade_type", "grade", ["offering_id", "grade_type"], schema="education"
    )

    op.create_table(
        "attendance",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("lesson_id", sa.Uuid(), sa.ForeignKey("education.lesson.id"), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        schema="education",
    )
    active_attendance = sa.text("deleted_at IS NULL")
    op.create_index(
        "uq_attendance_active",
        "attendance",
        ["lesson_id", "student_id"],
        unique=True,
        schema="education",
        postgresql_where=active_attendance,
        sqlite_where=active_attendance,
    )

    op.create_table(
        "statement",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("rows", jsonb_type, nullable=False),
        sa.Column("pdf_file_id", sa.Uuid()),
        sa.Column("formed_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        schema="education",
    )
    op.create_index(
        "uq_statement_offering_period_version",
        "statement",
        ["offering_id", "period_id", "version"],
        unique=True,
        schema="education",
    )

    op.create_table(
        "audit_record",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("entity", sa.String(64), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("before", nullable_jsonb_type),
        sa.Column("after", nullable_jsonb_type),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        schema="education",
    )
    op.create_index(
        "ix_audit_record_entity_created_at",
        "audit_record",
        ["entity", "entity_id", "created_at"],
        schema="education",
    )


def downgrade() -> None:
    """Удалить таблицы журнала; существующую шкалу оценивания сохранить."""
    for table in ("audit_record", "statement", "attendance", "grade", "lesson", "offering"):
        op.drop_table(table, schema="education")
