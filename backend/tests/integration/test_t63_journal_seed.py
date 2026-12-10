"""Проверка заполнения тестового журнала на отдельной PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import app
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup
from scripts.seed_t63_journal import (
    DISCIPLINE_ID,
    GROUP_ID,
    LESSON_IDS,
    OFFERING_ID,
    STUDENT_IDS,
    STUDENT_NAMES,
    seed_journal,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("trusted_resource_access")]
BACKEND = Path(__file__).resolve().parents[2]


async def test_journal_seed_can_be_repeated(monkeypatch):
    """Один скрипт создаёт ожидаемый набор и не дублирует его при повторе."""
    dsn = os.environ.get("LKS_T63_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную LKS_T63_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    env = os.environ.copy()
    env.update(APP_ENV="dev", LKS_DB_DSN=dsn)
    for command in (
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        [sys.executable, "-m", "scripts.seed_t63_journal"],
    ):
        await asyncio.to_thread(subprocess.run, command, cwd=BACKEND, env=env, check=True)
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            await seed_journal(session)
        async with engine.connect() as connection:
            assert dict(
                (
                    await connection.execute(
                        select(JournalStudent.id, JournalStudent.name).where(
                            JournalStudent.group_id == GROUP_ID
                        )
                    )
                ).all()
            ) == dict(zip(STUDENT_IDS, STUDENT_NAMES, strict=True))
            assert (
                await connection.scalar(
                    select(func.count()).select_from(ScheduleGroup).where(ScheduleGroup.source_id == GROUP_ID)
                )
                == 1
            )
            assert (
                await connection.scalar(
                    select(func.count())
                    .select_from(ScheduleDiscipline)
                    .where(ScheduleDiscipline.source_id == DISCIPLINE_ID)
                )
                == 1
            )
            offering_scale_id = await connection.scalar(
                select(Offering.grading_scale_id).where(Offering.id == OFFERING_ID)
            )
            five_point_scale_id = await connection.scalar(
                select(GradingScale.id).where(GradingScale.name == "Пятибалльная")
            )
            assert offering_scale_id is not None
            assert offering_scale_id == five_point_scale_id
            assert (
                await connection.scalar(
                    select(func.count()).select_from(Offering).where(Offering.id == OFFERING_ID)
                )
                == 1
            )
            assert (
                await connection.scalar(
                    select(func.count()).select_from(Lesson).where(Lesson.offering_id == OFFERING_ID)
                )
                == 10
            )
            assert (
                await connection.scalar(
                    select(func.count(func.distinct(Grade.student_id))).where(
                        Grade.offering_id == OFFERING_ID
                    )
                )
                == 20
            )
            assert set(
                (
                    await connection.scalars(select(Grade.student_id).where(Grade.offering_id == OFFERING_ID))
                ).all()
            ) == set(STUDENT_IDS)
            assert (
                await connection.scalar(
                    select(func.count()).select_from(Attendance).where(Attendance.lesson_id.in_(LESSON_IDS))
                )
                == 20
            )
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM lks_test_fixtures.t63_student s "
                        "JOIN education.grade g ON g.student_id = s.id "
                        "JOIN education.offering o ON o.id = g.offering_id AND o.group_id = s.group_id "
                        "WHERE o.id = :offering"
                    ),
                    {"offering": OFFERING_ID},
                )
                == 20
            )
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM education.offering o "
                        "JOIN lks_test_fixtures.t63_curriculum_unit u ON u.id = o.curriculum_unit_id "
                        "JOIN education.schedule_discipline d ON d.source_id = u.discipline_id "
                        "WHERE o.id = :offering AND d.source_id = :discipline"
                    ),
                    {"offering": OFFERING_ID, "discipline": DISCIPLINE_ID},
                )
                == 1
            )
        # Восстанавливаем состояние T6.3: оценки и исходная таблица seed уже есть,
        # а справочник T8 ещё не создан. Повторный запуск seed здесь скрыл бы регрессию.
        for direction, revision in (("downgrade", "20261130_01"), ("upgrade", "head")):
            await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "alembic", direction, revision],
                cwd=BACKEND,
                env=env,
                check=True,
            )
        monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
        route = f"/api/v1/journal/offerings/{OFFERING_ID}/grades"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": "Bearer dev"}
        ) as client:
            grades = await client.get(route)
            assert grades.status_code == 200
            assert {g["student"]["id"]: g["student"]["name"] for g in grades.json()} == {
                str(s): name for s, name in zip(STUDENT_IDS, STUDENT_NAMES, strict=True)
            }
            created = await client.post(
                route + ":bulk",
                json={"items": [{"student_id": str(STUDENT_IDS[0]), "grade_type": "exam", "value": "5"}]},
            )
            assert created.status_code == 200 and created.json()["created"] == 1
    finally:
        await engine.dispose()

    for command in (
        [sys.executable, "-m", "alembic", "downgrade", "base"],
        [sys.executable, "-m", "alembic", "upgrade", "head"],
    ):
        await asyncio.to_thread(subprocess.run, command, cwd=BACKEND, env=env, check=True)
