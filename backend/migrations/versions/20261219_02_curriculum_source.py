"""Происхождение данных сохранённого учебного плана."""

import sqlalchemy as sa
from alembic import op

revision = "20261219_02"
down_revision = "20261219_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохранить происхождение существующих снимков из представления."""
    schema = None if op.get_context().dialect.name == "sqlite" else "app"
    op.add_column(
        "individual_plan",
        sa.Column(
            "source_kind",
            sa.String(16),
            sa.CheckConstraint("source_kind IN ('view', 'native')", name="ck_individual_plan_source_kind"),
            nullable=False,
            server_default="view",
        ),
        schema=schema,
    )


def downgrade() -> None:
    """Удалить признак происхождения, сохранив данные учебного плана."""
    schema = None if op.get_context().dialect.name == "sqlite" else "app"
    op.drop_column("individual_plan", "source_kind", schema=schema)
