"""Ожидаемые параметры загрузки файла справки."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_02"
down_revision = "20261218_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать параметры загрузки с ограничениями размера и типа файла."""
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


def downgrade() -> None:
    """Удалить параметры загрузки, сохранив справки и их согласие."""
    op.drop_table("sick_leave_upload", schema="app")
