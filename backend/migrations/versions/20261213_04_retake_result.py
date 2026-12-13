"""Подтверждённый признак положительного результата пересдачи."""

import sqlalchemy as sa
from alembic import op

revision = "20261213_04"
down_revision = "20261213_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить положительность исходной оценки без вывода из её текста."""
    schema = None if op.get_context().dialect.name == "sqlite" else "education"
    op.add_column("retake_history", sa.Column("result_positive", sa.Boolean()), schema=schema)


def downgrade() -> None:
    """Удалить признак исходного результата пересдачи."""
    schema = None if op.get_context().dialect.name == "sqlite" else "education"
    op.drop_column("retake_history", "result_positive", schema=schema)
