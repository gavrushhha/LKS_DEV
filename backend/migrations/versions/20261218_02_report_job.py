"""Хранение фоновых заданий и расписаний отчётов."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_02"
down_revision = "20261218_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы заданий и расписаний с индексами."""
    op.create_table(
        "report_job",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("request", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_token", sa.Uuid(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("file_key", sa.String(512), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.CheckConstraint("status IN ('queued', 'running', 'done', 'failed')", name="ck_report_job_status"),
        schema="app",
    )
    op.create_index("ix_report_job_owner_hash", "report_job", ["owner_id", "request_hash"], schema="app")
    op.create_index("ix_report_job_status_created", "report_job", ["status", "created_at"], schema="app")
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
    """Удалить таблицы расписаний и заданий отчётов."""
    op.drop_table("report_schedule", schema="app")
    op.drop_table("report_job", schema="app")
