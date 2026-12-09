"""Проверки миграции версии шаблона ведомости."""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


def test_existing_statements_survive_template_migration_and_rollback() -> None:
    """Сохранить старые строки при добавлении поля и откате миграции."""
    path = Path(__file__).resolve().parents[2] / "migrations/versions/20261209_01_statement_template.py"
    spec = importlib.util.spec_from_file_location("statement_template_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"education": None}})
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE statement (id TEXT PRIMARY KEY, status TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO statement (id, status) VALUES ('old', 'draft')"))
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
        assert (
            connection.execute(text("SELECT template_version FROM statement WHERE id='old'")).scalar() is None
        )
        connection.execute(text("UPDATE statement SET template_version='v2' WHERE id='old'"))
        assert (
            connection.execute(text("SELECT template_version FROM statement WHERE id='old'")).scalar() == "v2"
        )
        with Operations.context(context):
            migration.downgrade()
        assert "template_version" not in {col["name"] for col in inspect(connection).get_columns("statement")}
        assert connection.execute(text("SELECT status FROM statement WHERE id='old'")).scalar() == "draft"
    engine.dispose()
