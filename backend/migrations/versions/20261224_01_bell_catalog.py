"""Независимая публикация звонковых сеток в БД ЛКС."""

import sqlalchemy as sa
from alembic import op

revision = "20261224_01"
down_revision = "20261220_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать хранилище без начальной публикации."""
    op.create_table(
        "bell_catalog",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("revision", sa.Uuid, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("failed", sa.Boolean, nullable=False),
        sa.Column("schedules", sa.JSON, nullable=False),
        sa.CheckConstraint("id = 1", name="ck_bell_catalog_singleton"),
        schema="education",
    )


def downgrade() -> None:
    """Удалить локальную публикацию, сохранив все снимки занятий."""
    op.drop_table("bell_catalog", schema="education")
