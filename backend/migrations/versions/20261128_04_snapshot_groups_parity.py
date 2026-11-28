"""Добавить чётность, вид занятия и академические группы в снимок расписания."""

import sqlalchemy as sa
from alembic import op

revision: str = "20261128_04"
down_revision: str | None = "20261127_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Расширить занятие и создать связи с академическими группами."""
    op.add_column("snapshot_schedule_entry", sa.Column("week_parity", sa.String(8), nullable=True))
    op.add_column("snapshot_schedule_entry", sa.Column("lesson_type", sa.String(32), nullable=True))
    op.create_table(
        "snapshot_entry_academic_group",
        sa.Column("snapshot_id", sa.Uuid(), primary_key=True),
        sa.Column("entry_id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), primary_key=True),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "entry_id"],
            ["snapshot_schedule_entry.snapshot_id", "snapshot_schedule_entry.source_id"],
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    """Удалить связи групп и добавленные поля занятия."""
    op.drop_table("snapshot_entry_academic_group")
    op.drop_column("snapshot_schedule_entry", "lesson_type")
    op.drop_column("snapshot_schedule_entry", "week_parity")
