"""Создание таблиц и связей снимка расписания Т2.

Revision ID: 20261127_01
Revises: None (в main нет миграций)
"""

import sqlalchemy as sa
from alembic import op

revision = "20261127_01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы снимков и справочников."""
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE SCHEMA IF NOT EXISTS education")
    op.create_table(
        "schedule_snapshot",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("scope", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('loading', 'ready', 'failed')", name="ck_schedule_snapshot_status"),
        sa.UniqueConstraint("scope", "id", name="uq_schedule_snapshot_scope_id"),
        schema="education",
    )
    op.create_table(
        "snapshot_schedule_entry",
        sa.Column(
            "snapshot_id",
            sa.Uuid(),
            sa.ForeignKey("education.schedule_snapshot.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("lesson_date", sa.Date(), nullable=False),
        sa.Column("pair_number", sa.Integer(), nullable=True),
        sa.Column("week_parity", sa.String(8), nullable=True),
        sa.Column("lesson_type", sa.String(32), nullable=True),
        sa.Column("start_minutes", sa.Integer(), nullable=True),
        sa.Column("end_minutes", sa.Integer(), nullable=True),
        sa.Column("activity", sa.Text(), nullable=True),
        sa.Column("place", sa.Text(), nullable=True),
        sa.Column("teachers", sa.Text(), nullable=True),
        sa.Column("groups", sa.Text(), nullable=True),
        sa.Column("source_updated_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint(
            "start_minutes IS NULL OR start_minutes BETWEEN 0 AND 1439", name="ck_entry_start"
        ),
        sa.CheckConstraint("end_minutes IS NULL OR end_minutes BETWEEN 0 AND 1439", name="ck_entry_end"),
        schema="education",
    )
    op.create_index(
        "ix_snapshot_entry_date",
        "snapshot_schedule_entry",
        ["snapshot_id", "lesson_date", "source_id"],
        schema="education",
    )
    op.create_table(
        "active_schedule_snapshot",
        sa.Column("scope", sa.String(255), primary_key=True),
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["scope", "snapshot_id"],
            ["education.schedule_snapshot.scope", "education.schedule_snapshot.id"],
            name="fk_active_snapshot_scope",
            ondelete="RESTRICT",
        ),
        schema="education",
    )
    op.create_table(
        "schedule_group",
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("title", sa.Text()),
        sa.Column("short_title", sa.Text()),
        sa.Column("archived", sa.Boolean()),
        schema="education",
    )
    op.create_table(
        "schedule_room",
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("number", sa.Text()),
        sa.Column("title", sa.Text()),
        sa.Column("building_source_id", sa.String(64)),
        schema="education",
    )
    op.create_table(
        "schedule_teacher",
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("role_guid", sa.String(64)),
        sa.Column("last_name", sa.Text()),
        sa.Column("first_name", sa.Text()),
        sa.Column("middle_name", sa.Text()),
        sa.Column("removal_date", sa.DateTime(timezone=False)),
        schema="education",
    )
    op.create_table(
        "schedule_discipline",
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("title", sa.Text()),
        sa.Column("number", sa.Text()),
        sa.Column("user_code", sa.Text()),
        sa.Column("source_guid", sa.String(64)),
        schema="education",
    )
    for table in ("schedule_group", "schedule_room", "schedule_teacher", "schedule_discipline"):
        op.create_index(
            f"ix_{table}_numeric_id",
            table,
            [sa.text("CAST(source_id AS BIGINT)"), "source_id"],
            schema="education",
        )
    for table, related_id in (
        ("snapshot_entry_teacher", "teacher_id"),
        ("snapshot_entry_room", "room_id"),
        ("snapshot_entry_study_group", "study_group_id"),
        ("snapshot_entry_discipline", "discipline_id"),
    ):
        op.create_table(
            table,
            sa.Column("snapshot_id", sa.Uuid(), primary_key=True),
            sa.Column("entry_id", sa.String(64), primary_key=True),
            sa.Column(related_id, sa.String(64), primary_key=True),
            sa.ForeignKeyConstraint(
                ["snapshot_id", "entry_id"],
                [
                    "education.snapshot_schedule_entry.snapshot_id",
                    "education.snapshot_schedule_entry.source_id",
                ],
                ondelete="CASCADE",
            ),
            schema="education",
        )
    op.create_table(
        "snapshot_entry_academic_group",
        sa.Column("snapshot_id", sa.Uuid(), primary_key=True),
        sa.Column("entry_id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), primary_key=True),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "entry_id"],
            ["education.snapshot_schedule_entry.snapshot_id", "education.snapshot_schedule_entry.source_id"],
            ondelete="CASCADE",
        ),
        schema="education",
    )

    for table, column in (
        ("snapshot_entry_teacher", "teacher_id"),
        ("snapshot_entry_room", "room_id"),
        ("snapshot_entry_study_group", "study_group_id"),
        ("snapshot_entry_discipline", "discipline_id"),
        ("snapshot_entry_academic_group", "group_id"),
    ):
        op.create_index(f"ix_{table}_entity", table, ["snapshot_id", column], schema="education")


def downgrade() -> None:
    """Удалить таблицы снимков и справочников."""
    op.drop_table("snapshot_entry_academic_group", schema="education")
    op.drop_table("snapshot_entry_discipline", schema="education")
    op.drop_table("snapshot_entry_study_group", schema="education")
    op.drop_table("snapshot_entry_room", schema="education")
    op.drop_table("snapshot_entry_teacher", schema="education")
    op.drop_table("schedule_discipline", schema="education")
    op.drop_table("schedule_teacher", schema="education")
    op.drop_table("schedule_room", schema="education")
    op.drop_table("schedule_group", schema="education")
    op.drop_table("active_schedule_snapshot", schema="education")
    op.drop_table("snapshot_schedule_entry", schema="education")
    op.drop_table("schedule_snapshot", schema="education")
