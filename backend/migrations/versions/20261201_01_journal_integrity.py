"""Мягкое удаление и целостность оценок и посещаемости.

Revision ID: 20261201_01
Revises: 20261130_02
"""

import sqlalchemy as sa
from alembic import op

revision = "20261201_01"
down_revision = "20261130_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Ограничить актуальные оценки и отметки и связать занятие с дисциплиной."""
    schema = None if op.get_bind().dialect.name == "sqlite" else "education"
    op.add_column("grade", sa.Column("deleted_at", sa.DateTime(timezone=True)), schema=schema)
    op.add_column("attendance", sa.Column("deleted_at", sa.DateTime(timezone=True)), schema=schema)
    with op.batch_alter_table("lesson", schema=schema) as batch:
        batch.create_unique_constraint("uq_lesson_id_offering", ["id", "offering_id"])
    with op.batch_alter_table("grade", schema=schema) as batch:
        batch.create_foreign_key(
            "fk_grade_lesson_offering",
            "lesson",
            ["lesson_id", "offering_id"],
            ["id", "offering_id"],
            referent_schema=schema,
        )
    for name in ("uq_grade_with_lesson", "uq_grade_without_lesson"):
        op.drop_index(name, table_name="grade", schema=schema)
    for name, columns, condition in (
        (
            "uq_grade_with_lesson",
            ["offering_id", "student_id", "lesson_id", "grade_type"],
            "lesson_id IS NOT NULL AND deleted_at IS NULL",
        ),
        (
            "uq_grade_without_lesson",
            ["offering_id", "student_id", "grade_type"],
            "lesson_id IS NULL AND deleted_at IS NULL",
        ),
        ("uq_attendance_active", ["lesson_id", "student_id"], "deleted_at IS NULL"),
    ):
        predicate = sa.text(condition)
        table = "attendance" if name == "uq_attendance_active" else "grade"
        op.create_index(
            name,
            table,
            columns,
            unique=True,
            schema=schema,
            postgresql_where=predicate,
            sqlite_where=predicate,
        )


def downgrade() -> None:
    """Вернуть прежние ограничения; перед откатом требуется сохранить данные удаления."""
    schema = None if op.get_bind().dialect.name == "sqlite" else "education"
    for name in ("grade", "attendance"):
        table = sa.table(name, sa.column("deleted_at"), schema=schema)
        if op.get_bind().scalar(sa.select(sa.exists().where(table.c.deleted_at.is_not(None)))):
            raise RuntimeError("Откат невозможен: есть мягко удалённые оценки или отметки посещаемости")
    op.drop_index("uq_attendance_active", table_name="attendance", schema=schema)
    for name in ("uq_grade_with_lesson", "uq_grade_without_lesson"):
        op.drop_index(name, table_name="grade", schema=schema)
    for name, columns, condition in (
        (
            "uq_grade_with_lesson",
            ["offering_id", "student_id", "lesson_id", "grade_type"],
            "lesson_id IS NOT NULL",
        ),
        ("uq_grade_without_lesson", ["offering_id", "student_id", "grade_type"], "lesson_id IS NULL"),
    ):
        predicate = sa.text(condition)
        op.create_index(
            name,
            "grade",
            columns,
            unique=True,
            schema=schema,
            postgresql_where=predicate,
            sqlite_where=predicate,
        )
    with op.batch_alter_table("grade", schema=schema) as batch:
        batch.drop_constraint("fk_grade_lesson_offering", type_="foreignkey")
    with op.batch_alter_table("lesson", schema=schema) as batch:
        batch.drop_constraint("uq_lesson_id_offering", type_="unique")
    op.drop_column("attendance", "deleted_at", schema=schema)
    op.drop_column("grade", "deleted_at", schema=schema)
