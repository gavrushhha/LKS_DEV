"""Индексы уникальности и фильтрации оценок журнала.

Revision ID: 20261130_02
Revises: 20261130_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261130_02"
down_revision = "20261130_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Защитить оценки от дублей и ускорить фильтрацию по студенту и занятию."""
    with_lesson = sa.text("lesson_id IS NOT NULL")
    without_lesson = sa.text("lesson_id IS NULL")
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


def downgrade() -> None:
    """Удалить индексы оценок, сохранив данные журнала."""
    for name in (
        "ix_grade_offering_lesson",
        "ix_grade_offering_student",
        "uq_grade_without_lesson",
        "uq_grade_with_lesson",
    ):
        op.drop_index(name, table_name="grade", schema="education")
