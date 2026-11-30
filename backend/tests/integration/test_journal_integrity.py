"""Проверки целостности журнала на отдельной PostgreSQL."""

import asyncio
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


async def test_journal_constraints():
    """Оценка связана со своей дисциплиной, а актуальные записи не дублируются."""
    dsn = os.getenv("LKS_T62_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную LKS_T62_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    env = os.environ.copy()
    env.update(APP_ENV="dev", LKS_DB_DSN=dsn)
    await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True
    )
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                params = {
                    "group_id": str(uuid4().int % 9_000_000_000_000_000_000 + 1),
                    "offering": uuid4(),
                    "other_offering": uuid4(),
                    "lesson": uuid4(),
                    "actor": uuid4(),
                    "student": uuid4(),
                }
                await connection.execute(
                    text(
                        "INSERT INTO education.schedule_group (source_id, title) VALUES (:group_id, 'test')"
                    ),
                    params,
                )
                await connection.execute(
                    text(
                        "INSERT INTO education.offering "
                        "(id, curriculum_unit_id, teacher_id, group_id, period_id) "
                        "VALUES (:id, :actor, :actor, :group_id, :actor)"
                    ),
                    [params | {"id": params[key]} for key in ("offering", "other_offering")],
                )
                await connection.execute(
                    text(
                        "INSERT INTO education.lesson (id, offering_id, date, pair_number, lesson_type) "
                        "VALUES (:lesson, :offering, CURRENT_DATE, 1, 'practice')"
                    ),
                    params,
                )
                grade = text(
                    "INSERT INTO education.grade "
                    "(id, offering_id, lesson_id, student_id, value, grade_type, "
                    "created_by, created_at, updated_at) "
                    "VALUES (:id, :offering, :lesson, :student, '5', 'current', :actor, now(), now())"
                )
                with pytest.raises(IntegrityError):
                    async with connection.begin_nested():
                        await connection.execute(
                            grade, params | {"id": uuid4(), "offering": params["other_offering"]}
                        )
                for lesson in (params["lesson"], None):
                    grade_id = uuid4()
                    values = params | {"id": grade_id, "lesson": lesson}
                    await connection.execute(grade, values)
                    with pytest.raises(IntegrityError):
                        async with connection.begin_nested():
                            await connection.execute(grade, values | {"id": uuid4()})
                    await connection.execute(
                        text("UPDATE education.grade SET deleted_at = now() WHERE id = :id"), {"id": grade_id}
                    )
                    await connection.execute(grade, values | {"id": uuid4()})
                attendance = text(
                    "INSERT INTO education.attendance (id, lesson_id, student_id, status) "
                    "VALUES (:id, :lesson, :student, :status)"
                )
                attendance_id = uuid4()
                values = params | {"id": attendance_id, "status": "present"}
                await connection.execute(attendance, values)
                with pytest.raises(IntegrityError):
                    async with connection.begin_nested():
                        await connection.execute(attendance, values | {"id": uuid4(), "status": "absent"})
                await connection.execute(
                    text("UPDATE education.attendance SET deleted_at = now() WHERE id = :id"),
                    {"id": attendance_id},
                )
                await connection.execute(attendance, values | {"id": uuid4(), "status": "absent"})

                def check_downgrade(sync_connection):
                    path = BACKEND / "migrations" / "versions" / "20261201_01_journal_integrity.py"
                    spec = importlib.util.spec_from_file_location("journal_integrity_revision", path)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    with Operations.context(MigrationContext.configure(sync_connection)):
                        with pytest.raises(RuntimeError, match="мягко удалённые"):
                            module.downgrade()

                await connection.run_sync(check_downgrade)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
