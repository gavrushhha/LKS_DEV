"""Практики, НИР, факультативы и составные варианты ИУП."""

import sqlalchemy as sa
from alembic import op

revision = "20261219_03"
down_revision = "20261219_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавить тип и ссылки элемента, сохранив прежние записи дисциплин."""
    schema = None if op.get_context().dialect.name == "sqlite" else "app"
    with op.batch_alter_table("plan_item", schema=schema) as table:
        table.add_column(sa.Column("kind", sa.String(16), nullable=False, server_default="discipline"))
        table.add_column(sa.Column("source_registry_id", sa.String(128), nullable=True))
        table.add_column(sa.Column("elective_option", sa.String(128), nullable=True))
        table.alter_column("discipline_id", existing_type=sa.String(64), nullable=True)
        table.create_check_constraint(
            "ck_plan_item_registry",
            "(kind IN ('discipline', 'facultative') AND discipline_id IS NOT NULL "
            "AND source_registry_id IS NULL) "
            "OR (kind IN ('practice', 'research', 'attestation') AND discipline_id IS NULL "
            "AND source_registry_id IS NOT NULL AND offering_id IS NULL)",
        )
        table.create_check_constraint(
            "ck_plan_item_elective_option",
            "(elective_group IS NULL OR kind = 'discipline') AND "
            "(elective_option IS NULL OR elective_group IS NOT NULL)",
        )


def downgrade() -> None:
    """Откатить пустое расширение схемы без потери элементов и вариантов."""
    context = op.get_context()
    schema = None if context.dialect.name == "sqlite" else "app"
    incompatible = (
        "SELECT 1 FROM plan_item WHERE kind <> 'discipline' OR elective_option IS NOT NULL"
        if schema is None
        else "SELECT 1 FROM app.plan_item WHERE kind <> 'discipline' OR elective_option IS NOT NULL"
    )
    message = "Откат недоступен, пока сохранены новые виды элементов или составные варианты"
    if context.as_sql and schema is not None:
        op.execute(f"DO $$ BEGIN IF EXISTS ({incompatible}) THEN RAISE EXCEPTION '{message}'; END IF; END $$")
    elif op.get_bind().execute(sa.text(f"{incompatible} LIMIT 1")).first() is not None:
        raise RuntimeError(message)
    with op.batch_alter_table("plan_item", schema=schema) as table:
        table.drop_constraint("ck_plan_item_elective_option", type_="check")
        table.drop_constraint("ck_plan_item_registry", type_="check")
        table.alter_column("discipline_id", existing_type=sa.String(64), nullable=False)
        table.drop_column("elective_option")
        table.drop_column("source_registry_id")
        table.drop_column("kind")
