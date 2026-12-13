"""Объединение миграций outbox и зачётки с версией прогресса."""

import sqlalchemy as sa
from alembic import op

revision = "20261213_03"
down_revision = ("20261207_01", "20261213_02")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить версию входов для кэша прогресса."""
    schema = None if op.get_context().dialect.name == "sqlite" else "education"
    op.add_column("transcript_snapshot", sa.Column("progress_revision", sa.Uuid()), schema=schema)


def downgrade() -> None:
    """Удалить версию входов без изменения содержимого зачётки."""
    schema = None if op.get_context().dialect.name == "sqlite" else "education"
    op.drop_column("transcript_snapshot", "progress_revision", schema=schema)
