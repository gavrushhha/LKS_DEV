"""Хранилище событий для транзакционной публикации.

Revision ID: 20261207_01
Revises: 20261206_03
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261207_01"
down_revision = "20261206_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицу ожидающих отправки событий."""
    op.create_table(
        "outbox_event",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("data", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        schema="education",
    )


def downgrade() -> None:
    """Удалить таблицу событий."""
    op.drop_table("outbox_event", schema="education")
