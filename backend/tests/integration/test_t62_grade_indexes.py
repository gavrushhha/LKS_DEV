"""Проверка индексов и уникальности оценок на отдельной PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


async def test_grade_indexes_on_postgres():
    """Проверить дубликаты с занятием и без него, а также планы фильтрации."""
    dsn = os.environ.get("LKS_T62_TEST_DSN", "")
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
                offering_id, lesson_id, actor_id, student_id = (uuid4() for _ in range(4))
                group_id = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
                params = {
                    "offering": offering_id,
                    "lesson": lesson_id,
                    "actor": actor_id,
                    "student": student_id,
                    "group_id": group_id,
                }
                await connection.execute(
                    text(
                        "INSERT INTO education.schedule_group (source_id, title) "
                        "VALUES (:group_id, 'TEST-GROUP')"
                    ),
                    params,
                )
                await connection.execute(
                    text(
                        "INSERT INTO education.offering "
                        "(id, curriculum_unit_id, teacher_id, group_id, period_id) "
                        "VALUES (:offering, :actor, :actor, :group_id, :actor)"
                    ),
                    params,
                )
                await connection.execute(
                    text(
                        "INSERT INTO education.lesson (id, offering_id, date, pair_number, lesson_type) "
                        "VALUES (:lesson, :offering, CURRENT_DATE, 1, 'lecture')"
                    ),
                    params,
                )
                insert = text(
                    "INSERT INTO education.grade "
                    "(id, offering_id, lesson_id, student_id, value, grade_type, "
                    "created_by, created_at, updated_at) "
                    "VALUES (:id, :offering, :lesson, :student, '5', :grade_type, :actor, now(), now())"
                )
                for lesson in (lesson_id, None):
                    values = params | {"id": uuid4(), "lesson": lesson, "grade_type": "current"}
                    await connection.execute(insert, values)
                    with pytest.raises(IntegrityError):
                        async with connection.begin_nested():
                            await connection.execute(insert, values | {"id": uuid4()})
                    await connection.execute(insert, values | {"id": uuid4(), "grade_type": "exam"})

                await connection.execute(
                    text(
                        "INSERT INTO education.grade "
                        "(id, offering_id, student_id, value, grade_type, "
                        "created_by, created_at, updated_at) "
                        "SELECT md5(:prefix || n::text)::uuid, :offering, md5(n::text)::uuid, "
                        "'5', 'current', :actor, now(), now() FROM generate_series(1, 20000) AS n"
                    ),
                    params | {"prefix": str(uuid4())},
                )
                await connection.execute(text("ANALYZE education.grade"))
                for query, expected in (
                    (
                        "EXPLAIN (FORMAT JSON) SELECT * FROM education.grade "
                        "WHERE offering_id = :offering AND student_id = :student AND deleted_at IS NULL",
                        "ix_grade_offering_student",
                    ),
                    (
                        "EXPLAIN (FORMAT JSON) SELECT * FROM education.grade "
                        "WHERE offering_id = :offering AND lesson_id = :lesson AND deleted_at IS NULL",
                        "ix_grade_offering_lesson",
                    ),
                    (
                        "EXPLAIN (FORMAT JSON) SELECT * FROM education.grade "
                        "WHERE offering_id = :offering AND grade_type = 'exam' AND deleted_at IS NULL",
                        "ix_grade_offering_grade_type",
                    ),
                ):
                    plan = await connection.scalar(text(query), params)
                    assert expected in str(plan), plan
                    assert "Seq Scan" not in str(plan), plan
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()

    for command in (
        [sys.executable, "-m", "alembic", "downgrade", "7b44e6b809df"],
        [sys.executable, "-m", "alembic", "upgrade", "head"],
    ):
        await asyncio.to_thread(subprocess.run, command, cwd=BACKEND, env=env, check=True)
