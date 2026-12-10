"""Тестовый набор журнала для локальной разработки и интеграционных тестов."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup
from scripts._common import validate_lks_write_dsn

GROUP_ID = "9000000000000063001"
DISCIPLINE_ID = "9000000000000063002"
GROUP_TITLE = "ТЕСТ-ЖУРНАЛ"
DISCIPLINE_TITLE = "Основы программирования (тест)"
_IDS = json.loads((Path(__file__).parent / "fixtures" / "t63_ids.json").read_text(encoding="utf-8"))


def fixture_id(name: str) -> UUID:
    """Получить стабильный идентификатор элемента тестового набора."""
    return UUID(_IDS[name])


OFFERING_ID = fixture_id("offering")
STUDENT_IDS = tuple(fixture_id(f"student/{number}") for number in range(1, 21))
LESSON_IDS = tuple(fixture_id(f"lesson/{number}") for number in range(1, 11))
STUDENT_NAMES = (
    "Иванов Алексей",
    "Петрова Мария",
    "Сидоров Максим",
    "Смирнова Анна",
    "Кузнецов Илья",
    "Попова София",
    "Васильев Кирилл",
    "Соколова Дарья",
    "Морозов Артём",
    "Волкова Алиса",
    "Фёдоров Даниил",
    "Лебедева Полина",
    "Козлов Михаил",
    "Новикова Ева",
    "Орлов Никита",
    "Макарова Ксения",
    "Зайцев Матвей",
    "Семёнова Ольга",
    "Егоров Павел",
    "Павлова Алина",
)


def validate_seed_dsn(dsn: str, app_env: str) -> str:
    """Разрешить заполнение только отдельной локальной БД разработки или тестов."""
    if app_env != "dev":
        raise ValueError("Тестовые данные разрешены только при APP_ENV=dev")
    validated = validate_lks_write_dsn(dsn)
    url = make_url(validated)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"localhost", "127.0.0.1", "::1", "postgres"}
        or not (url.database or "").lower().endswith(("_test", "_dev"))
    ):
        raise ValueError("Нужна локальная PostgreSQL БД с именем *_test или *_dev")
    return validated


async def seed_journal(session: AsyncSession) -> None:
    """Добавить группу, дисциплину и записи журнала без перезаписи данных."""
    await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
    existing_group = await session.get(ScheduleGroup, GROUP_ID)
    existing_discipline = await session.get(ScheduleDiscipline, DISCIPLINE_ID)
    if (existing_group is not None and existing_group.title != GROUP_TITLE) or (
        existing_discipline is not None and existing_discipline.title != DISCIPLINE_TITLE
    ):
        raise ValueError("Идентификатор тестового справочника уже занят другими данными")
    await session.execute(
        insert(ScheduleGroup)
        .values(source_id=GROUP_ID, title=GROUP_TITLE, short_title=GROUP_TITLE, archived=False)
        .on_conflict_do_nothing(index_elements=["source_id"])
    )
    await session.execute(
        insert(ScheduleDiscipline)
        .values(source_id=DISCIPLINE_ID, title=DISCIPLINE_TITLE, number="DEMO-01")
        .on_conflict_do_nothing(index_elements=["source_id"])
    )
    await session.execute(text("CREATE SCHEMA IF NOT EXISTS lks_test_fixtures"))
    await session.execute(
        text(
            "CREATE TABLE IF NOT EXISTS lks_test_fixtures.t63_student ("
            "id uuid PRIMARY KEY, group_id varchar(64) NOT NULL, name text NOT NULL)"
        )
    )
    await session.execute(
        text(
            "CREATE TABLE IF NOT EXISTS lks_test_fixtures.t63_curriculum_unit ("
            "id uuid PRIMARY KEY, discipline_id varchar(64) NOT NULL)"
        )
    )
    await session.execute(
        text(
            "INSERT INTO lks_test_fixtures.t63_student (id, group_id, name) "
            "VALUES (:id, :group_id, :name) ON CONFLICT (id) DO NOTHING"
        ),
        [
            {"id": student_id, "group_id": GROUP_ID, "name": name}
            for student_id, name in zip(STUDENT_IDS, STUDENT_NAMES, strict=True)
        ],
    )
    await session.execute(
        text(
            "INSERT INTO lks_test_fixtures.t63_curriculum_unit (id, discipline_id) "
            "VALUES (:id, :discipline_id) ON CONFLICT (id) DO NOTHING"
        ),
        {"id": fixture_id("curriculum_unit"), "discipline_id": DISCIPLINE_ID},
    )
    await session.execute(
        insert(JournalStudent).on_conflict_do_nothing(index_elements=["id"]),
        [
            {"id": sid, "name": name, "group_id": GROUP_ID}
            for sid, name in zip(STUDENT_IDS, STUDENT_NAMES, strict=True)
        ],
    )
    teacher_id = fixture_id("teacher")
    grading_scale_id = await session.scalar(
        select(GradingScale.id).where(GradingScale.name == "Пятибалльная")
    )
    await session.execute(
        insert(Offering)
        .values(
            id=OFFERING_ID,
            curriculum_unit_id=fixture_id("curriculum_unit"),
            teacher_id=teacher_id,
            group_id=GROUP_ID,
            period_id=fixture_id("period"),
            grading_scale_id=grading_scale_id,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    lessons = [
        {
            "id": lesson_id,
            "offering_id": OFFERING_ID,
            "date": date(2026, 9, 1) + timedelta(days=7 * index),
            "pair_number": 2,
            "lesson_type": "practice",
            "topic": f"Тестовое занятие {index + 1}",
            "extra": True,
        }
        for index, lesson_id in enumerate(LESSON_IDS)
    ]
    await session.execute(insert(Lesson).values(lessons).on_conflict_do_nothing(index_elements=["id"]))
    timestamp = datetime(2026, 11, 15, 12, tzinfo=UTC)
    grades = [
        {
            "id": fixture_id(f"grade/{index + 1}"),
            "offering_id": OFFERING_ID,
            "lesson_id": LESSON_IDS[index % len(LESSON_IDS)],
            "student_id": student_id,
            "value": str(3 + index % 3),
            "grade_type": "current",
            "created_by": teacher_id,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        for index, student_id in enumerate(STUDENT_IDS)
    ]
    attendance = [
        {
            "id": fixture_id(f"attendance/{index + 1}"),
            "lesson_id": LESSON_IDS[index % len(LESSON_IDS)],
            "student_id": student_id,
            "status": "absent" if index % 7 == 0 else "present",
        }
        for index, student_id in enumerate(STUDENT_IDS)
    ]
    await session.execute(insert(Grade).values(grades).on_conflict_do_nothing())
    await session.execute(insert(Attendance).values(attendance).on_conflict_do_nothing())


async def _seed() -> None:
    """Заполнить предварительно мигрированную локальную БД."""
    dsn = validate_seed_dsn(settings.lks_db_dsn.get_secret_value(), settings.app_env)
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            await seed_journal(session)
            count = await session.scalar(select(Offering.id).where(Offering.id == OFFERING_ID))
            if count is None:
                raise RuntimeError("Тестовая дисциплина журнала не создана")
        print("Тестовый журнал: 1 группа, 1 дисциплина, 20 студентов, 10 занятий")
    finally:
        await engine.dispose()


def main() -> None:
    """Запустить заполнение тестового журнала."""
    asyncio.run(_seed())


if __name__ == "__main__":
    main()
