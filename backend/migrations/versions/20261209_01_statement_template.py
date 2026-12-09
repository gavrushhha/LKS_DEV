"""Добавить версию шаблона документа к ведомости.

Revision ID: 20261209_01
Revises: 20261130_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261209_01"
down_revision = "20261130_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить поле без изменения существующих ведомостей."""
    schema = None if op.get_context().dialect.name == "sqlite" else "education"
    op.add_column("statement", sa.Column("template_version", sa.String(64), nullable=True), schema=schema)


def downgrade() -> None:
    """Удалить поле версии шаблона."""
    schema = None if op.get_context().dialect.name == "sqlite" else "education"
    op.drop_column("statement", "template_version", schema=schema)
