"""Шаблоны студенческих заявок и их вложения."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261219_05"
down_revision = "20261219_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы заявок в согласованной схеме."""
    op.execute("CREATE SCHEMA IF NOT EXISTS app")
    document = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "request_template",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("code", sa.String(100), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(50), nullable=False),
        sa.Column("fields", document, nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("code", "version"),
        sa.CheckConstraint("version > 0"),
        schema="app",
    )
    # Шаблон не содержит сведений о студенте; источник академических данных подключается отдельно.
    op.execute(
        """INSERT INTO app.request_template (id, code, version, title, kind, fields, is_active)
        VALUES ('c1700000-0000-4000-8000-000000000001', 'study_certificate', 1,
                'Справка об обучении', 'study_certificate',
                '{"fields": [{"name": "delivery", "type": "string", "required": true},
                             {"name": "pickup_location", "type": "string", "required": false}]}'::jsonb,
                true)"""
    )
    op.create_table(
        "student_request",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("template_id", sa.Uuid(), sa.ForeignKey("app.request_template.id"), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("scope_id", sa.String(255), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("template_snapshot", document, nullable=False),
        sa.Column("answers", document, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('draft', 'accepted', 'in_progress', 'ready', 'issued')"),
        schema="app",
    )
    op.create_index("ix_app_student_request_student_id", "student_request", ["student_id"], schema="app")
    op.create_index("ix_app_student_request_scope_id", "student_request", ["scope_id"], schema="app")
    op.create_table(
        "request_attachment",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), sa.ForeignKey("app.student_request.id"), nullable=False),
        sa.Column("object_key", sa.String(512), nullable=False, unique=True),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(255), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("size >= 0"),
        schema="app",
    )
    op.create_index(
        "ix_app_request_attachment_request_id", "request_attachment", ["request_id"], schema="app"
    )


def downgrade() -> None:
    """Удалить таблицы заявок, сохранив саму схему."""
    op.drop_table("request_attachment", schema="app")
    op.drop_table("student_request", schema="app")
    op.drop_table("request_template", schema="app")
