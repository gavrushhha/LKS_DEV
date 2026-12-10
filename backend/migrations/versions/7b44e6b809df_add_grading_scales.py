"""Создать таблицу шкал оценивания, базовые шкалы и триграммные индексы дисциплин.

Revision ID: 7b44e6b809df
Revises: 20261127_01
"""

from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7b44e6b809df"
down_revision: str | None = "20261127_01"
branch_labels: str | None = None
depends_on: str | None = None

_DICTIONARY_CODE_WHITESPACE = (
    " \t\n\r\f\v\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
_BASE_GRADING_SCALES = [
    {
        "id": UUID("22989c54-a40d-4cab-8b29-0e7b753d65b1"),
        "name": "Пятибалльная",
        "values": ["2", "3", "4", "5"],
        "pass_value": "3",
        "brs_thresholds": [
            {"min_points": 0, "grade": "2"},
            {"min_points": 60.5, "grade": "3"},
            {"min_points": 74, "grade": "4"},
            {"min_points": 89.5, "grade": "5"},
        ],
    },
    {
        "id": UUID("394b0e56-bbde-4d83-b42c-5795cfc8469d"),
        "name": "Зачётная",
        "values": ["Не зачтено", "Зачтено"],
        "pass_value": "Зачтено",
        "brs_thresholds": None,
    },
]


def _create_trgm_indexes(schema: str) -> None:
    """Создать GIN-индексы pg_trgm для поиска дисциплин в указанной схеме."""
    op.create_index(
        "ix_schedule_discipline_title_trgm",
        "schedule_discipline",
        ["title"],
        schema=schema,
        postgresql_using="gin",
        postgresql_ops={"title": "gin_trgm_ops"},
    )
    code_expr = sa.func.coalesce(
        sa.func.nullif(sa.func.trim(sa.text("user_code"), _DICTIONARY_CODE_WHITESPACE), ""),
        sa.func.nullif(sa.func.trim(sa.text("number"), _DICTIONARY_CODE_WHITESPACE), ""),
    ).label("code_expr")
    op.create_index(
        "ix_schedule_discipline_code_trgm",
        "schedule_discipline",
        [code_expr],
        schema=schema,
        postgresql_using="gin",
        postgresql_ops={"code_expr": "gin_trgm_ops"},
    )


def upgrade() -> None:
    """Создать таблицу grading_scale с базовыми шкалами и GIN-индексы поиска дисциплин."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect == "postgresql":
        op.execute("CREATE SCHEMA IF NOT EXISTS education")
    values_type = postgresql.ARRAY(sa.Text()).with_variant(sa.JSON(), "sqlite")
    thresholds_type = postgresql.JSONB(none_as_null=True).with_variant(sa.JSON(none_as_null=True), "sqlite")
    grading_scale_table = op.create_table(
        "grading_scale",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("values", values_type, nullable=False),
        sa.Column("pass_value", sa.Text(), nullable=True),
        sa.Column("brs_thresholds", thresholds_type, nullable=True),
        schema="education",
    )
    if grading_scale_table is not None:
        op.bulk_insert(grading_scale_table, _BASE_GRADING_SCALES)

    if dialect == "postgresql":
        has_trgm = bind.scalar(
            sa.text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm')")
        )
        if not has_trgm:
            op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        _create_trgm_indexes("education")
        if bind.scalar(sa.text("SELECT to_regclass('public.schedule_discipline') IS NOT NULL")):
            _create_trgm_indexes("public")


def downgrade() -> None:
    """Удалить триграммные индексы дисциплин и таблицу grading_scale."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for schema in ("education", "public"):
            for index_name in ("ix_schedule_discipline_code_trgm", "ix_schedule_discipline_title_trgm"):
                op.execute(f"DROP INDEX IF EXISTS {schema}.{index_name}")
    op.drop_table("grading_scale", schema="education")
