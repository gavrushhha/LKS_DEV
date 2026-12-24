"""Привязки закреплений и история РПД и ФОС на существующих ключах журнала."""

import sqlalchemy as sa
from alembic import op

revision = "20261224_01"
down_revision = "20261220_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить зависимые таблицы без перенумерации и объединения существующих назначений."""
    op.create_table(
        "discipline_offering",
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), primary_key=True),
        sa.Column("registry_id", sa.Uuid(), nullable=False),
        sa.Column("part_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        schema="app",
    )
    for kind in ("rpd", "fos"):
        op.create_table(
            f"{kind}_version",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("size", sa.Integer(), nullable=False),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("offering_id", "version", name=f"uq_{kind}_version"),
            sa.CheckConstraint("version > 0 AND size > 0", name=f"ck_{kind}_version"),
            schema="app",
        )


def downgrade() -> None:
    """Удалить таблицы курсов, сохранив назначения и ссылки прежних модулей."""
    for table in ("fos_version", "rpd_version", "discipline_offering"):
        op.drop_table(table, schema="app")
