"""Индекс срока хранения bulk и перенос состава прежнего dev-seed T6.3."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "20261206_02"
down_revision = "20261206_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_education_bulk_request_expires_at", "bulk_request", ["expires_at"], schema="education"
    )
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or settings.app_env != "dev":
        return
    if bind.scalar(sa.text("SELECT to_regclass('lks_test_fixtures.t63_student')")) is not None:
        op.execute("""
            INSERT INTO education.journal_student (id, name, group_id)
            SELECT id, name, group_id FROM lks_test_fixtures.t63_student
            ON CONFLICT (id) DO NOTHING
        """)


def downgrade() -> None:
    op.drop_index("ix_education_bulk_request_expires_at", table_name="bulk_request", schema="education")
