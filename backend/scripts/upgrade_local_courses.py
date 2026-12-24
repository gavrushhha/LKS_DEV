"""Однократный переход локальной базы дисциплин с прежнего номера миграции."""

import asyncio
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from scripts._common import validate_lks_write_dsn

_OLD = "20261224_01"
_NEW = "20261224_courses_roster"
_LINK = "FOREIGN KEY (offering_id) REFERENCES education.offering(id)"
_VERSION_COLUMNS = {
    "id": "uuid",
    "offering_id": "uuid",
    "version": "integer",
    "size": "integer",
    "sha256": "character varying(64)",
    "created_by": "uuid",
    "created_at": "timestamp with time zone",
}
_OFFERING_COLUMNS = {
    "offering_id": "uuid",
    "registry_id": "uuid",
    "part_id": "uuid",
    "title": "character varying(500)",
    "active": "boolean",
}


def _verify_legacy_tables(connection: Connection, with_links: bool) -> None:
    """Сверить фактическую схему с прежней миграцией независимо от текущих моделей."""
    # Не допускать изменения таблиц между проверкой и сменой метки.
    connection.execute(
        text("LOCK TABLE app.discipline_offering, app.rpd_version, app.fos_version IN SHARE MODE")
    )
    tables = ["discipline_offering", "rpd_version", "fos_version"]
    if with_links:
        connection.execute(text("LOCK TABLE app.student_roster_link IN SHARE MODE"))
        tables.append("student_roster_link")
    for name in tables:
        version = name in ("rpd_version", "fos_version")
        columns = _VERSION_COLUMNS if version else _OFFERING_COLUMNS
        if name == "student_roster_link":
            columns = {"student_id": "uuid", "source_id": "bigint"}
        actual = connection.execute(
            text("""
            SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   pg_get_expr(d.adbin, d.adrelid), a.attidentity::text, a.attgenerated::text
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
            LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
            WHERE c.relnamespace = 'app'::regnamespace AND c.relname = :name
              AND c.relkind = 'r' AND NOT c.relispartition AND a.attnum > 0 AND NOT a.attisdropped
        """),
            {"name": name},
        )
        if set(actual) != {
            (key, kind, True, "now()" if key == "created_at" else None, "", "")
            for key, kind in columns.items()
        }:
            raise ValueError
        definitions = connection.execute(
            text("""
            SELECT conname, pg_get_constraintdef(oid), convalidated
            FROM pg_catalog.pg_constraint
            WHERE conrelid = to_regclass(:table) AND contype <> 'n'
        """),
            {"table": "app." + name},
        )
        expected = {
            (f"{name}_pkey", "PRIMARY KEY (id)" if version else "PRIMARY KEY (offering_id)", True),
            (f"{name}_offering_id_fkey", _LINK, True),
        }
        if version:
            expected.add((f"uq_{name}", "UNIQUE (offering_id, version)", True))
            expected.add((f"ck_{name}", "CHECK (((version > 0) AND (size > 0)))", True))
        if name == "student_roster_link":
            expected = {
                ("student_roster_link_pkey", "PRIMARY KEY (student_id)", True),
                ("student_roster_link_source_id_key", "UNIQUE (source_id)", True),
                (
                    "student_roster_link_student_id_fkey",
                    "FOREIGN KEY (student_id) REFERENCES education.journal_student(id)",
                    True,
                ),
            }
        if set(definitions) != expected:
            raise ValueError


def upgrade_local(connection: Connection) -> None:
    """Дополнить прежнюю локальную схему дисциплин недостающими таблицами."""
    connection.execute(text("SET LOCAL lock_timeout = '3s'"))
    connection.execute(text("LOCK TABLE public.alembic_version IN EXCLUSIVE MODE"))
    versions = list(connection.scalars(text("SELECT version_num FROM public.alembic_version")))
    inspector = inspect(connection)
    # Та же метка использована в отдельной ветке для каталога звонков.
    if versions not in ([_OLD], [_NEW]) or inspector.has_table("bell_catalog", schema="education"):
        raise ValueError
    with_links = versions == [_NEW]
    if inspector.has_table("student_roster_link", schema="app") != with_links:
        raise ValueError
    if not {"discipline_offering", "rpd_version", "fos_version"}.issubset(
        inspector.get_table_names(schema="app")
    ):
        raise ValueError
    _verify_legacy_tables(connection, with_links)
    directory = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations"))
    revision = directory.get_revision(_NEW)
    bells = directory.get_revision(_OLD)
    if (
        revision is None
        or revision.down_revision != _OLD
        or bells is None
        or bells.down_revision != "20261220_01"
    ):
        raise ValueError
    with Operations.context(MigrationContext.configure(connection)):
        bells.module.upgrade()
        if with_links:
            return
        revision.module.add_roster_links()
    connection.execute(
        text("UPDATE public.alembic_version SET version_num=:new WHERE version_num=:old"),
        {"new": _NEW, "old": _OLD},
    )


async def run() -> None:
    """Подключиться к явно настроенной локальной базе разработки."""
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
            "Переход отменён. Проверьте локальную БД, исходную ревизию и состав таблиц."
        ) from None
