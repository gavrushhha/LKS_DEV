"""Внешняя идентичность и метаданные электронной ведомости."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261212_02"
down_revision = "20261212_01"
branch_labels = None
depends_on = None

_COLUMNS = {
    "source_guid": sa.Uuid(),
    "source_identity_hash": sa.String(64),
    "kind": sa.String(32),
    "source_status": sa.String(64),
    "workflow_state": sa.String(32),
    "number": sa.String(128),
    "discipline": sa.String(500),
    "period": sa.String(500),
    "fixed_at": sa.DateTime(timezone=True),
    "signed_at": sa.DateTime(timezone=True),
    "signed_by": sa.Uuid(),
    "template_id": sa.String(128),
    "imported_at": sa.DateTime(timezone=True),
}


def upgrade() -> None:
    """Расширить представление без генерации внешних GUID для старых строк."""
    schema = "education" if op.get_bind().dialect.name == "postgresql" else None
    if schema is not None:
        op.alter_column(
            "statement",
            "status",
            existing_type=sa.String(32),
            type_=sa.String(64),
            existing_nullable=False,
            schema=schema,
        )
    for name, kind in _COLUMNS.items():
        op.add_column("statement", sa.Column(name, kind, nullable=True), schema=schema)
    op.add_column(
        "statement",
        sa.Column("signature_stub", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=schema,
    )
    op.add_column(
        "statement",
        sa.Column("workflow_revision", sa.Integer(), nullable=False, server_default="1"),
        schema=schema,
    )
    op.add_column(
        "statement",
        sa.Column("local_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=schema,
    )
    op.add_column("statement", sa.Column("pending_workflow_action", sa.String(32)), schema=schema)
    op.add_column(
        "statement",
        sa.Column("period_generation", sa.Integer(), nullable=False, server_default="1"),
        schema=schema,
    )
    op.create_table(
        "statement_file",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("statement_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_revision", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.String(500), nullable=False),
        sa.Column("media_type", sa.String(128), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("template_id", sa.String(128), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        schema=schema,
    )
    op.create_index("ix_statement_file_statement_id", "statement_file", ["statement_id"], schema=schema)
    op.create_index("ix_statement_file_expires_at", "statement_file", ["expires_at"], schema=schema)
    op.create_table(
        "statement_period",
        sa.Column("offering_id", sa.Uuid(), primary_key=True),
        sa.Column("period_id", sa.Uuid(), primary_key=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("reopened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reopened_by", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        schema=schema,
    )
    op.create_table(
        "statement_revision",
        sa.Column("statement_id", sa.Uuid(), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("snapshot", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(1000)),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        schema=schema,
    )
    op.add_column(
        "statement",
        sa.Column("source_signature_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=schema,
    )
    op.create_index("uq_statement_source_guid", "statement", ["source_guid"], unique=True, schema=schema)
    op.drop_index("uq_statement_offering_period_version", table_name="statement", schema=schema)
    op.create_index(
        "ix_statement_offering_period_version",
        "statement",
        ["offering_id", "period_id", "version"],
        schema=schema,
    )
    op.create_table(
        "statement_event",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("statement_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("envelope", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        schema=schema,
    )
    op.create_index(
        "ix_education_statement_event_statement_id", "statement_event", ["statement_id"], schema=schema
    )
    op.create_table(
        "statement_import_request",
        sa.Column("key", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("result", postgresql.JSONB().with_variant(sa.JSON(), "sqlite")),
        schema=schema,
    )
    op.create_index(
        "ix_education_statement_import_request_expires_at",
        "statement_import_request",
        ["expires_at"],
        schema=schema,
    )


def downgrade() -> None:
    """Удалить расширение, отказав при несовместимых с прежней уникальностью данных."""
    schema = "education" if op.get_bind().dialect.name == "postgresql" else None
    # Индекс первым: конфликт не должен частично удалить данные.
    op.create_index(
        "uq_statement_offering_period_version",
        "statement",
        ["offering_id", "period_id", "version"],
        unique=True,
        schema=schema,
    )
    if schema is not None:
        op.alter_column(
            "statement",
            "status",
            existing_type=sa.String(64),
            type_=sa.String(32),
            existing_nullable=False,
            schema=schema,
        )
    op.drop_index("ix_statement_file_expires_at", table_name="statement_file", schema=schema)
    op.drop_index("ix_statement_file_statement_id", table_name="statement_file", schema=schema)
    op.drop_table("statement_file", schema=schema)
    op.drop_table("statement_period", schema=schema)
    op.drop_column("statement", "pending_workflow_action", schema=schema)
    op.drop_column("statement", "period_generation", schema=schema)
    op.drop_table("statement_revision", schema=schema)
    op.drop_column("statement", "local_pending", schema=schema)
    op.drop_column("statement", "workflow_revision", schema=schema)
    op.drop_table("statement_import_request", schema=schema)
    op.drop_table("statement_event", schema=schema)
    op.drop_index("ix_statement_offering_period_version", table_name="statement", schema=schema)
    op.drop_index("uq_statement_source_guid", table_name="statement", schema=schema)
    op.drop_column("statement", "source_signature_confirmed", schema=schema)
    op.drop_column("statement", "signature_stub", schema=schema)
    for name in reversed(_COLUMNS):
        op.drop_column("statement", name, schema=schema)
