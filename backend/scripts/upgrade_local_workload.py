"""Безопасный переход локального снимка нагрузки на общую цепочку миграций."""

import asyncio
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from scripts._common import validate_lks_write_dsn

_OLD = "20261224_02"
_NEW = "20261224_workload"
_CHAIN = ("20261224_01", "20261224_courses_roster", _NEW)
_SHAPES = {
    "workload_plan": {
        "offering_id": "uuid",
        "teacher_id": "uuid",
        "period_id": "uuid",
        "curriculum_unit_id": "uuid",
        "group_id": "character varying(64)",
        "date_from": "date",
        "date_to": "date",
        "as_of": "timestamp with time zone",
        "details": "jsonb",
    },
    "workload_fact": {
        "offering_id": "uuid",
        "event_id": "character varying(64)",
        "lesson_date": "date",
        "hours": "integer",
    },
}
_CONSTRAINTS = {
    "workload_plan": {
        "PRIMARY KEY (offering_id)",
        "FOREIGN KEY (offering_id) REFERENCES education.offering(id)",
        "CHECK ((date_from <= date_to))",
    },
    "workload_fact": {
        "PRIMARY KEY (offering_id, event_id)",
        "FOREIGN KEY (offering_id) REFERENCES app.workload_plan(offering_id) ON DELETE CASCADE",
        "CHECK ((hours > 0))",
    },
}


def _verify(connection: Connection) -> None:
    connection.execute(text("LOCK TABLE app.workload_plan, app.workload_fact IN ACCESS EXCLUSIVE MODE"))
    for name, columns in _SHAPES.items():
        actual = connection.execute(
            text("""
            SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   a.atthasdef, a.attidentity::text, a.attgenerated::text
            FROM pg_catalog.pg_attribute a
            JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
            WHERE c.relnamespace='app'::regnamespace AND c.relname=:name
              AND c.relkind='r' AND NOT c.relispartition AND a.attnum>0 AND NOT a.attisdropped
        """),
            {"name": name},
        )
        if set(actual) != {(key, kind, True, False, "", "") for key, kind in columns.items()}:
            raise ValueError
        definitions = connection.execute(
            text("""
            SELECT pg_get_constraintdef(oid), convalidated FROM pg_catalog.pg_constraint
            WHERE conrelid=to_regclass(:table) AND contype <> 'n'
        """),
            {"table": "app." + name},
        )
        if set(definitions) != {(value, True) for value in _CONSTRAINTS[name]}:
            raise ValueError


def upgrade_local(connection: Connection) -> None:
    """Дополнить только прежнюю схему нагрузки внутри транзакции вызывающего кода."""
    connection.execute(text("SET LOCAL lock_timeout = '3s'"))
    connection.execute(text("LOCK TABLE public.alembic_version IN EXCLUSIVE MODE"))
    if list(connection.scalars(text("SELECT version_num FROM public.alembic_version"))) != [_OLD]:
        raise ValueError
    _verify(connection)
    directory = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations"))
    parent = "20261220_01"
    with Operations.context(MigrationContext.configure(connection)):
        for name in _CHAIN:
            revision = directory.get_revision(name)
            if revision is None or revision.down_revision != parent:
                raise ValueError
            if name == _NEW:
                revision.module.upgrade_bindings()
            else:
                revision.module.upgrade()
            parent = name
    # Версия 0 сохраняет прежние строки, но не подтверждает их для новых назначений.
    connection.execute(
        text("ALTER TABLE app.workload_plan ADD COLUMN binding_revision bigint NOT NULL DEFAULT 0")
    )
    connection.execute(text("ALTER TABLE app.workload_plan ALTER COLUMN binding_revision DROP DEFAULT"))
    connection.execute(
        text("UPDATE public.alembic_version SET version_num=:new WHERE version_num=:old"),
        {"old": _OLD, "new": _NEW},
    )


async def run() -> None:
    """Проверить явно настроенную локальную базу разработки до записи."""
    dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    url = make_url(dsn)
    if settings.app_env != "dev" or url.host not in {"localhost", "127.0.0.1", "::1"} or url.query:
        raise ValueError
    engine = create_lks_engine(dsn)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(upgrade_local)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (ValueError, OSError, SQLAlchemyError):
        raise SystemExit(
            "Переход отменён. Проверьте локальную БД, исходную ревизию и таблицы нагрузки."
        ) from None
