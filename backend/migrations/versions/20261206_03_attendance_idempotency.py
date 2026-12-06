"""Отдельное хранилище ключей посещаемости без изменения таблицы Т8.

Revision ID: 20261206_03
Revises: 20261206_02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261206_03"
down_revision = "20261206_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать область результатов посещаемости, сохранив прежние ключи оценок."""
    op.create_table(
        "attendance_bulk_request",
        sa.Column("key", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column(
            "result",
            postgresql.JSONB(none_as_null=True).with_variant(sa.JSON(none_as_null=True), "sqlite"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        schema="education",
    )


def downgrade() -> None:
    """Удалить только временное хранилище результатов посещаемости."""
    op.drop_table("attendance_bulk_request", schema="education")
