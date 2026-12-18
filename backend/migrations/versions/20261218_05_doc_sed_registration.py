"""Сохранённые регистрации документов в заменяемом провайдере СЭД."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_05"
down_revision = "20261218_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать связи с СЭД и локальное состояние регистраций stub-провайдера."""
    op.create_table(
        "doc_sed_registration",
        sa.Column("doc_id", sa.Uuid(), sa.ForeignKey("app.doc_item.id"), primary_key=True),
        sa.Column("provider", sa.String(16), primary_key=True),
        sa.Column("external_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.CheckConstraint("provider IN ('stub', 'real')", name="ck_doc_sed_provider"),
        sa.CheckConstraint("status IN ('registered', 'completed', 'rejected')", name="ck_doc_sed_status"),
        sa.CheckConstraint("length(trim(external_id)) > 0", name="ck_doc_sed_external_id"),
        sa.UniqueConstraint("provider", "external_id", name="uq_doc_sed_external_id"),
        schema="app",
    )


def downgrade() -> None:
    """Удалить регистрации СЭД, сохранив документы, вложения и согласования."""
    op.drop_table("doc_sed_registration", schema="app")
