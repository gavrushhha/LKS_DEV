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
from app.models.courses import DisciplineOffering, FosVersion, RpdVersion
from scripts._common import validate_lks_write_dsn

_OLD = "20261224_01"
_NEW = "20261224_courses_roster"


def upgrade_local(connection: Connection) -> None:
    """Добавить таблицу связей только к прежней локальной схеме дисциплин."""
    connection.execute(text("SET LOCAL lock_timeout = '3s'"))
    connection.execute(text("LOCK TABLE public.alembic_version IN EXCLUSIVE MODE"))
    versions = list(connection.scalars(text("SELECT version_num FROM public.alembic_version")))
    inspector = inspect(connection)
    # Та же метка использована в отдельной ветке для каталога звонков.
    if versions != [_OLD] or inspector.has_table("bell_catalog", schema="education"):
        raise ValueError
    if inspector.has_table("student_roster_link", schema="app"):
        raise ValueError
    for model in (DisciplineOffering, RpdVersion, FosVersion):
        columns = inspector.get_columns(model.__tablename__, schema="app")
        if {row["name"] for row in columns} != set(model.__table__.columns.keys()):
            raise ValueError
    directory = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations"))
    revision = directory.get_revision(_NEW)
    if revision is None or revision.down_revision != "20261220_01":
        raise ValueError
    with Operations.context(MigrationContext.configure(connection)):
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
