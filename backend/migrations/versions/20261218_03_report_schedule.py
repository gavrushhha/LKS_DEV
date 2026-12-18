"""Хранение расписаний формирования отчётов."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_03"
down_revision = "20261218_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицу расписаний отчётов."""
    op.create_table(
        "report_schedule",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("cron_expression", sa.String(128), nullable=False),
        sa.Column("request", sa.JSON(), nullable=False),
        schema="app",
    )
    op.create_index("ix_app_report_schedule_owner_id", "report_schedule", ["owner_id"], schema="app")


def downgrade() -> None:
    """Удалить таблицу расписаний."""
    op.drop_table("report_schedule", schema="app")
