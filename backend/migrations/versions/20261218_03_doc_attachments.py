"""Параметры загрузки и подтверждённые вложения документов преподавателя."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_03"
down_revision = "20261218_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать вложения с ограничением размера и связью с документом."""
    op.create_table(
        "doc_attachment",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("doc_id", sa.Uuid(), sa.ForeignKey("app.doc_item.id"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(127), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("ready", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("size_bytes > 0", name="ck_doc_attachment_size"),
        sa.CheckConstraint("length(trim(filename)) > 0", name="ck_doc_attachment_filename"),
        schema="app",
    )
    op.create_index("ix_doc_attachment_document", "doc_attachment", ["doc_id"], schema="app")


def downgrade() -> None:
    """Удалить метаданные вложений, сохранив документы и маршруты."""
    op.drop_table("doc_attachment", schema="app")
