"""Захват предметных изменений в PostgreSQL для доставки в Тандем."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261208_01"
down_revision = "20261206_03"
branch_labels = None
depends_on = None

# Имена из данной версии схемы, в порядке ссылок между таблицами.
_PROJECTIONS = (
    "schedule_group",
    "schedule_room",
    "schedule_teacher",
    "schedule_discipline",
    "journal_student",
)
_AUTHORED = ("grading_scale", "offering", "lesson", "grade", "attendance", "statement")
_TABLES = _PROJECTIONS + _AUTHORED
_DEMO_OFFERING = "ea6cbd7b-bee2-43d2-889c-81a24e03074a"


def upgrade() -> None:
    """Установить захват и сформировать начальные записи под общей блокировкой."""
    postgres = op.get_bind().dialect.name == "postgresql"
    op.create_table(
        "tandem_outbox",
        sa.Column(
            "id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), sa.Identity(), primary_key=True
        ),
        sa.Column(
            "message_id",
            sa.Uuid(),
            nullable=False,
            unique=True,
            server_default=sa.text("gen_random_uuid()") if postgres else None,
        ),
        sa.Column("source_table", sa.Text(), nullable=False),
        sa.Column("record_id", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.CheckConstraint("operation IN ('insert','update','delete')", name="ck_tandem_outbox_operation"),
        schema="education",
    )
    op.create_index(
        "ix_tandem_outbox_pending",
        "tandem_outbox",
        ["id"],
        schema="education",
        postgresql_where=sa.text("delivered_at IS NULL"),
    )
    op.create_index(
        "ix_tandem_outbox_record", "tandem_outbox", ["source_table", "record_id", "id"], schema="education"
    )
    if not postgres:
        return
    op.execute(
        """
        CREATE FUNCTION education.capture_tandem_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            previous jsonb;
            current_row jsonb;
            previous_visible boolean;
            current_visible boolean;
            key_name text := TG_ARGV[0];
        BEGIN
            IF current_setting('lks.tandem_capture', true) = 'off' THEN
                RETURN NULL;
            END IF;
            IF TG_OP <> 'INSERT' THEN
                previous := to_jsonb(OLD);
            END IF;
            IF TG_OP <> 'DELETE' THEN
                current_row := to_jsonb(NEW);
            END IF;
            IF current_row IS NOT DISTINCT FROM previous THEN
                RETURN NULL;
            END IF;
            previous_visible := previous IS NOT NULL AND previous->>'deleted_at' IS NULL;
            current_visible := current_row IS NOT NULL AND current_row->>'deleted_at' IS NULL;
            IF previous_visible AND
               (NOT current_visible OR previous->>key_name <> current_row->>key_name) THEN
                INSERT INTO education.tandem_outbox(source_table, record_id, operation, payload)
                    VALUES (TG_TABLE_NAME, previous->>key_name, 'delete', previous);
            END IF;
            IF current_visible THEN
                INSERT INTO education.tandem_outbox(source_table, record_id, operation, payload)
                VALUES (TG_TABLE_NAME, current_row->>key_name,
                        CASE WHEN previous_visible AND previous->>key_name = current_row->>key_name
                             THEN 'update' ELSE 'insert' END, current_row);
            END IF;
            RETURN NULL;
        END $$;
        """
    )
    for table in _TABLES:
        key_name = "source_id" if table.startswith("schedule_") else "id"
        op.execute(
            f"CREATE TRIGGER tandem_capture AFTER INSERT OR UPDATE OR DELETE ON education.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION education.capture_tandem_change('{key_name}')"
        )

    # CREATE TRIGGER locks each source against DML until the upgrade commits.
    # Existing projections came from Tandem; there is no local origin to replay.
    for table in _AUTHORED:
        predicates = []
        if table in ("attendance", "grade"):
            predicates.append("src.deleted_at IS NULL")
        if table != "grading_scale":
            offering = {
                "offering": "src.id",
                "attendance": "(SELECT l.offering_id FROM education.lesson l WHERE l.id = src.lesson_id)",
            }.get(table, "src.offering_id")
            predicates.append(
                f"(to_regnamespace('lks_test_fixtures') IS NULL OR {offering} <> '{_DEMO_OFFERING}'::uuid)"
            )
        where = " WHERE " + " AND ".join(predicates) if predicates else ""
        op.execute(
            f"INSERT INTO education.tandem_outbox(source_table, record_id, operation, payload) "  # noqa: S608
            f"SELECT '{table}', src.id::text, 'insert', to_jsonb(src) FROM education.{table} src"
            f"{where} ORDER BY src.id"
        )


def downgrade() -> None:
    """Удалить захват изменений и очередь исходящих сообщений."""
    if op.get_bind().dialect.name == "postgresql":
        for table in _TABLES:
            op.execute(f"DROP TRIGGER tandem_capture ON education.{table}")
        op.execute("DROP FUNCTION education.capture_tandem_change()")
    op.drop_table("tandem_outbox", schema="education")
