"""Надёжные задания и дедупликация уведомлений о справках."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_03"
down_revision = "20261218_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить очередь подготовки и уникальность пары справка/адресат."""
    op.create_table(
        "sick_leave_notification_batch",
        sa.Column("sick_leave_id", sa.Uuid(), sa.ForeignKey("app.sick_leave.id"), primary_key=True),
        sa.Column("group_id", sa.String(64), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("planned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.CheckConstraint("attempts >= 0", name="ck_sick_leave_notification_attempts"),
        schema="app",
    )
    op.create_index(
        "ix_sick_leave_notification_pending",
        "sick_leave_notification_batch",
        ["planned_at", "next_attempt_at", "queued_at"],
        schema="app",
    )
    op.create_table(
        "sick_leave_notification",
        sa.Column("sick_leave_id", sa.Uuid(), sa.ForeignKey("app.sick_leave.id"), primary_key=True),
        sa.Column("recipient_id", sa.Uuid(), primary_key=True),
        sa.Column("event_id", sa.Uuid(), nullable=False, unique=True),
        schema="app",
    )


def downgrade() -> None:
    """Удалить очередь и дедупликацию, сохранив справки, журнал и существующий outbox."""
    op.drop_table("sick_leave_notification", schema="app")
    op.drop_table("sick_leave_notification_batch", schema="app")
