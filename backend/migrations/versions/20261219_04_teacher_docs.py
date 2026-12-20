"""Документы преподавателя, согласование, вложения и регистрации в СЭД."""

import sqlalchemy as sa
from alembic import op

revision = "20261219_04"
down_revision = "20261219_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создать таблицы документооборота в порядке зависимостей."""
    if op.get_context().dialect.name != "sqlite":
        op.execute(sa.schema.CreateSchema("app", if_not_exists=True))
    op.create_table(
        "doc_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("type", sa.String(64), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("owner_teacher_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("length(trim(type)) > 0", name="ck_doc_item_type"),
        sa.CheckConstraint("length(trim(title)) > 0", name="ck_doc_item_title"),
        sa.CheckConstraint(
            "status IN ('draft', 'in_review', 'approved', 'rejected', 'archived')", name="ck_doc_item_status"
        ),
        schema="app",
    )
    op.create_index("ix_doc_item_owner_status", "doc_item", ["owner_teacher_id", "status"], schema="app")
    op.create_table(
        "doc_route_step",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("doc_id", sa.Uuid(), sa.ForeignKey("app.doc_item.id"), nullable=False),
        sa.Column("order", sa.Integer(), nullable=False),
        sa.Column("assignee_role", sa.String(64), nullable=True),
        sa.Column("assignee_user_id", sa.Uuid(), nullable=True),
        sa.Column("resolved_user_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint('"order" > 0', name="ck_doc_route_step_order"),
        sa.CheckConstraint(
            "(assignee_role IS NOT NULL AND assignee_user_id IS NULL) OR "
            "(assignee_role IS NULL AND assignee_user_id IS NOT NULL)",
            name="ck_doc_route_step_assignee",
        ),
        sa.CheckConstraint(
            "assignee_role IS NULL OR length(trim(assignee_role)) > 0", name="ck_doc_route_step_role"
        ),
        sa.UniqueConstraint("doc_id", "order", name="uq_doc_route_step_order"),
        sa.UniqueConstraint("id", "doc_id", name="uq_doc_route_step_document"),
        schema="app",
    )
    op.create_table(
        "doc_approval_task",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("doc_id", sa.Uuid(), nullable=False),
        sa.Column("step_id", sa.Uuid(), nullable=False),
        sa.Column("assignee_user_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("decision_result", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["step_id", "doc_id"],
            ["app.doc_route_step.id", "app.doc_route_step.doc_id"],
            name="fk_doc_approval_task_step_document",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name="ck_doc_approval_task_status"
        ),
        sa.UniqueConstraint("step_id", name="uq_doc_approval_task_step"),
        schema="app",
    )
    op.create_index(
        "ix_doc_approval_task_assignee_status",
        "doc_approval_task",
        ["assignee_user_id", "status"],
        schema="app",
    )
    op.create_index("ix_doc_approval_task_document", "doc_approval_task", ["doc_id"], schema="app")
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
    """Удалить таблицы документооборота в обратном порядке зависимостей."""
    op.drop_table("doc_sed_registration", schema="app")
    op.drop_table("doc_attachment", schema="app")
    op.drop_table("doc_approval_task", schema="app")
    op.drop_table("doc_route_step", schema="app")
    op.drop_table("doc_item", schema="app")
