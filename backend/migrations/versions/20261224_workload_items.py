"""Единая строка внешнего плана и атрибуты расчёта факта."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261224_workload_items"
down_revision = "20261224_workload"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохранить прежние назначения и развернуть план без повторов общих потоков."""
    postgres = op.get_bind().dialect.name == "postgresql"
    schema = "app" if postgres else None
    prefix = "app." if postgres else ""
    op.rename_table("workload_plan", "workload_snapshot", schema=schema)
    op.execute(f"ALTER TABLE {prefix}workload_snapshot RENAME COLUMN as_of TO last_sync_at")
    op.add_column(
        "workload_snapshot",
        sa.Column("cursor", sa.BigInteger(), nullable=False, server_default="0"),
        schema=schema,
    )
    op.create_table(
        "workload_plan",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("teacher_id", sa.Uuid(), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column(
            "discipline_offering_id", sa.Uuid(), sa.ForeignKey("education.offering.id", ondelete="SET NULL")
        ),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("external_id", sa.String(64), nullable=False),
        sa.Column("work_type", sa.String(255), nullable=False),
        sa.Column("hours_plan", sa.Numeric(22, 2), nullable=False),
        sa.Column("rate", sa.Numeric(20, 4)),
        sa.Column("extras", JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.UniqueConstraint("source", "external_id", name="uq_workload_plan_source"),
        schema="app",
    )
    op.create_index(
        "ix_workload_plan_teacher_period", "workload_plan", ["teacher_id", "period_id"], schema="app"
    )
    # Прежний снимок не связывал каждую ставку и выплату с конкретной
    # строкой плана. Сохраняем их в исходном виде до нового импорта.
    items = "jsonb_each_text(s.details->'items')" if postgres else "json_each(s.details, '$.items')"
    op.execute(f"""
        UPDATE {prefix}workload_snapshot AS s SET cursor=coalesce(
            (SELECT max(CAST(i.key AS bigint)) FROM {items} AS i), 0
        )
    """)  # noqa: S608
    origin = "coalesce(s.details->>'source','tandem')" if postgres else "'tandem'"
    op.execute(f"""
        INSERT INTO {prefix}workload_plan
            (teacher_id, period_id, discipline_offering_id, source, external_id,
             work_type, hours_plan, extras)
        SELECT teacher_id, period_id, CASE WHEN copies=1 THEN offering_id END,
               origin, external_id, 'unspecified', CAST(amount AS numeric)/100.0, '{{}}'
        FROM (
            SELECT s.teacher_id, s.period_id, s.offering_id, i.key AS external_id, i.value AS amount,
                   {origin} AS origin,
                   count(*) OVER (PARTITION BY {origin}, i.key) AS copies,
                   row_number() OVER (PARTITION BY {origin}, i.key ORDER BY s.last_sync_at DESC,
                                                  s.offering_id) AS seq
            FROM {prefix}workload_snapshot AS s, {items} AS i
        ) AS rows WHERE seq=1
    """)  # noqa: S608
    op.execute(f"ALTER TABLE {prefix}workload_fact RENAME COLUMN hours TO hours_fact")
    for name, kind in (
        ("teacher_id", sa.Uuid()),
        ("period_id", sa.Uuid()),
        ("source", sa.String(32)),
        ("work_type", sa.String(255)),
    ):
        op.add_column("workload_fact", sa.Column(name, kind), schema=schema)
    op.execute(f"""
        UPDATE {prefix}workload_fact AS f SET teacher_id=s.teacher_id, period_id=s.period_id,
               source='schedule', work_type='unspecified'
        FROM {prefix}workload_snapshot AS s WHERE f.offering_id=s.offering_id
    """)  # noqa: S608
    if postgres:
        _restore_attributes()
    with op.batch_alter_table("workload_fact", schema=schema) as batch:
        for name in ("teacher_id", "period_id", "source", "work_type"):
            batch.alter_column(name, nullable=False)
        batch.create_check_constraint("ck_workload_source", "source IN ('schedule', 'journal', 'manual')")
        batch.create_index("ix_workload_fact_teacher_period", ["teacher_id", "period_id"])


def _restore_attributes() -> None:
    # У старой проекции с единственным назначением все позиции ссылаются на
    # одну ставку. При нескольких назначениях нужна явная связь с позицией.
    op.execute("""
        WITH items AS (
            SELECT DISTINCT ON (s.details->>'source', i.key)
                   coalesce(s.details->>'source','tandem') AS origin, i.key,
                   s.details->'links'->i.key AS link, s.details->'rates' AS rates,
                   s.details->'supplements' AS payments
            FROM app.workload_snapshot AS s, jsonb_each(s.details->'items') AS i
            ORDER BY s.details->>'source', i.key, s.last_sync_at DESC, s.offering_id
        ), mapped AS (
            SELECT *, (SELECT count(*) FROM jsonb_each(rates))=1 AS single_rate
            FROM items
        )
        UPDATE app.workload_plan AS p
        SET work_type=coalesce(m.link->>'work_type','unspecified'),
            rate=CAST(CASE WHEN m.single_rate
                THEN (SELECT value->>'staff_rate' FROM jsonb_each(m.rates))
                ELSE m.rates->(m.link->>'assignment')->>'staff_rate' END AS numeric),
            extras=coalesce(CASE WHEN m.single_rate THEN m.payments ELSE (
                SELECT jsonb_object_agg(key,value) FROM jsonb_each(m.payments)
                WHERE key IN (SELECT jsonb_array_elements_text(m.link->'payments'))
            ) END, '{}')
        FROM mapped m WHERE p.external_id=m.key AND p.source=m.origin
    """)
    op.execute("""
        UPDATE app.workload_fact AS f
        SET work_type=coalesce(s.details->'fact_metadata'->f.event_id->>'work_type','unspecified'),
            source=coalesce(s.details->'fact_metadata'->f.event_id->>'source','schedule')
        FROM app.workload_snapshot AS s WHERE f.offering_id=s.offering_id
    """)
    op.execute("""
        UPDATE app.workload_snapshot SET details=details-'fact_metadata' WHERE details ? 'fact_metadata'
    """)


def downgrade() -> None:
    """Вернуть исходную проекцию с сохранёнными часами, выплатами и привязками."""
    postgres = op.get_bind().dialect.name == "postgresql"
    schema = "app" if postgres else None
    prefix = "app." if postgres else ""
    if postgres:
        op.execute("""
            UPDATE app.workload_snapshot AS s
            SET details=jsonb_set(s.details, '{fact_metadata}', m.events)
            FROM (
                SELECT offering_id, jsonb_object_agg(
                    event_id,jsonb_build_object('work_type',work_type,'source',source)
                ) AS events
                FROM app.workload_fact GROUP BY offering_id
            ) AS m WHERE s.offering_id=m.offering_id
        """)
    with op.batch_alter_table("workload_fact", schema=schema) as batch:
        batch.drop_index("ix_workload_fact_teacher_period")
        batch.drop_constraint("ck_workload_source", type_="check")
        for name in ("teacher_id", "period_id", "source", "work_type"):
            batch.drop_column(name)
    op.execute(f"ALTER TABLE {prefix}workload_fact RENAME COLUMN hours_fact TO hours")
    op.drop_table("workload_plan", schema="app")
    op.drop_column("workload_snapshot", "cursor", schema=schema)
    op.execute(f"ALTER TABLE {prefix}workload_snapshot RENAME COLUMN last_sync_at TO as_of")
    op.rename_table("workload_snapshot", "workload_plan", schema=schema)
