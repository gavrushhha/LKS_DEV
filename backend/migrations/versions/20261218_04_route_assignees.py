"""Фиксация конкретных согласующих при запуске маршрута документа."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_04"
down_revision = "20261218_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить снимок пользователя для назначенных по роли шагов."""
    schema = None if op.get_context().dialect.name == "sqlite" else "app"
    op.add_column("doc_route_step", sa.Column("resolved_user_id", sa.Uuid(), nullable=True), schema=schema)


def downgrade() -> None:
    """Удалить снимок согласующего, сохранив шаги и задачи."""
    schema = None if op.get_context().dialect.name == "sqlite" else "app"
    op.drop_column("doc_route_step", "resolved_user_id", schema=schema)
