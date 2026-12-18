"""Справки о болезни, параметры файлов, связи с журналом и уведомления."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_01"
down_revision = "20261215_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать справки, связи с журналом, параметры загрузки и очередь уведомлений."""
    if op.get_context().dialect.name != "sqlite":
        op.execute(sa.schema.CreateSchema("app", if_not_exists=True))
    op.create_table(
        "sick_leave",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("from", sa.Date(), nullable=False),
        sa.Column("to", sa.Date(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint('"from" <= "to"', name="ck_sick_leave_period"),
        sa.CheckConstraint("status IN ('draft', 'submitted')", name="ck_sick_leave_status"),
        sa.CheckConstraint(
            "status <> 'submitted' OR consent_at IS NOT NULL", name="ck_sick_leave_submitted_consent"
        ),
        sa.CheckConstraint(
            "status <> 'submitted' OR file_id IS NOT NULL", name="ck_sick_leave_submitted_file"
        ),
        schema="app",
    )
    op.create_index("ix_sick_leave_student_period", "sick_leave", ["student_id", "from", "to"], schema="app")
    op.create_table(
        "sick_leave_lesson",
        sa.Column("sick_leave_id", sa.Uuid(), sa.ForeignKey("app.sick_leave.id"), primary_key=True),
        sa.Column("lesson_id", sa.Uuid(), sa.ForeignKey("education.lesson.id"), primary_key=True),
        schema="app",
    )
    op.create_index("ix_sick_leave_lesson_lesson_id", "sick_leave_lesson", ["lesson_id"], schema="app")
    op.create_table(
        "sick_leave_upload",
        sa.Column("file_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "sick_leave_id", sa.Uuid(), sa.ForeignKey("app.sick_leave.id"), nullable=False, unique=True
        ),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("size_bytes > 0", name="ck_sick_leave_upload_size"),
        sa.CheckConstraint(
            "media_type IN ('application/pdf', 'image/jpeg', 'image/png')", name="ck_sick_leave_upload_type"
        ),
        schema="app",
    )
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
    """Удалить таблицы справок, сохранив общие схемы, журнал и outbox."""
    op.drop_table("sick_leave_notification", schema="app")
    op.drop_table("sick_leave_notification_batch", schema="app")
    op.drop_table("sick_leave_upload", schema="app")
    op.drop_table("sick_leave_lesson", schema="app")
    op.drop_table("sick_leave", schema="app")
