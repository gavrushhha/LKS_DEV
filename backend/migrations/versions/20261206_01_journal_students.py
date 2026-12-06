"""Локальный справочник студентов журнала."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_01"
down_revision = "20261203_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "journal_student",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("group_id", sa.String(64)),
        schema="education",
    )
    op.create_index(
        "ix_education_journal_student_group_id", "journal_student", ["group_id"], schema="education"
    )


def downgrade() -> None:
    op.drop_table("journal_student", schema="education")
