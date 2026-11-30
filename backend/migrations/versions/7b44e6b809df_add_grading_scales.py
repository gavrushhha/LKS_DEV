"""Создать таблицу шкал оценивания и триграммные индексы поиска дисциплин.

Revision ID: 7b44e6b809df
Revises: 20261127_01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.models.schedule_dictionary import DICTIONARY_CODE_WHITESPACE

revision: str = "7b44e6b809df"
down_revision: str | None = "20261127_01"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Создать таблицу grading_scale и GIN-индексы pg_trgm для поиска дисциплин."""
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("CREATE SCHEMA IF NOT EXISTS education")
    op.create_table(
        "grading_scale",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("values", postgresql.ARRAY(sa.Text()).with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("pass_value", sa.Text(), nullable=True),
        sa.Column("brs_thresholds", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=True),
        schema="education",
    )
    if dialect == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        op.create_index(
            "ix_schedule_discipline_title_trgm",
            "schedule_discipline",
            ["title"],
            schema="education",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        )
        code_expr = sa.func.coalesce(
            sa.func.nullif(sa.func.trim(sa.text("user_code"), DICTIONARY_CODE_WHITESPACE), ""),
            sa.func.nullif(sa.func.trim(sa.text("number"), DICTIONARY_CODE_WHITESPACE), ""),
        ).label("code_expr")
        op.create_index(
            "ix_schedule_discipline_code_trgm",
            "schedule_discipline",
            [code_expr],
            schema="education",
            postgresql_using="gin",
            postgresql_ops={"code_expr": "gin_trgm_ops"},
        )


def downgrade() -> None:
    """Удалить триграммные индексы дисциплин и таблицу grading_scale."""
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("ix_schedule_discipline_code_trgm", table_name="schedule_discipline", schema="education")
        op.drop_index("ix_schedule_discipline_title_trgm", table_name="schedule_discipline", schema="education")
    op.drop_table("grading_scale", schema="education")
