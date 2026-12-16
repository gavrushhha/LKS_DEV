"""Проверка миграции работ в изолированной тестовой PostgreSQL."""

import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration
THESIS_MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "20261215_01_thesis.py"


@pytest.mark.asyncio
async def test_thesis_migration_postgres():
    """Проверить создание, уникальность и откат внутри транзакции PostgreSQL."""
    dsn = os.getenv("LKS_T21_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T21_TEST_DSN отдельной тестовой базы")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL с именем *_test")
    spec = importlib.util.spec_from_file_location("thesis_revision", THESIS_MIGRATION)
    assert spec and spec.loader
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                exists = await connection.scalar(
                    text("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'app')")
                )
                if exists:
                    pytest.skip("Для проверки требуется отдельная тестовая БД без схемы app")

                def upgrade(sync_connection):
                    context = MigrationContext.configure(sync_connection)
                    with Operations.context(context):
                        revision.upgrade()
                    indexes = inspect(sync_connection).get_indexes("thesis_review", schema="app")
                    assert any(index["column_names"] == ["version_id"] for index in indexes)
                    assert {"thesis_work", "thesis_version", "thesis_review"} <= set(
                        inspect(sync_connection).get_table_names(schema="app")
                    )

                await connection.run_sync(upgrade)
                work, student, supervisor = uuid4(), uuid4(), uuid4()
                await connection.execute(
                    text(
                        "INSERT INTO app.thesis_work (id, type, student_id, supervisor_id) "
                        "VALUES (:id, 'course', :student, :supervisor)"
                    ),
                    {"id": work, "student": student, "supervisor": supervisor},
                )
                query = text(
                    "INSERT INTO app.thesis_version (id, work_id, n, file_id) VALUES (:id, :work, 1, :file)"
                )
                await connection.execute(query, {"id": uuid4(), "work": work, "file": uuid4()})
                with pytest.raises(IntegrityError):
                    async with connection.begin_nested():
                        await connection.execute(query, {"id": uuid4(), "work": work, "file": uuid4()})

                def downgrade(sync_connection):
                    context = MigrationContext.configure(sync_connection)
                    with Operations.context(context):
                        revision.downgrade()
                    assert not inspect(sync_connection).get_table_names(schema="app")

                await connection.run_sync(downgrade)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
