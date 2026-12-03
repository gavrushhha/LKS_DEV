"""Хранение результатов идемпотентных запросов к журналу.

Revision ID: 20261203_01
Revises: 20261130_01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261203_01"
down_revision = "20261130_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицу результатов массовых запросов."""
    op.create_table(
        "bulk_request",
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
    """Удалить таблицу результатов массовых запросов."""
    op.drop_table("bulk_request", schema="education")
