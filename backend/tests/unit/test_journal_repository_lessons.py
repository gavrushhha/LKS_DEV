"""Проверки SQL-выборки занятий журнала T7.2."""

from datetime import date
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models.base import Base
from app.models.journal import Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository

OFFERING_ID = UUID(int=1)
OTHER_OFFERING_ID = UUID(int=2)
EMPTY_OFFERING_ID = UUID(int=3)
PERIOD_ID = UUID(int=4)
FIRST_DAY = date(2026, 9, 1)
SECOND_DAY = date(2026, 9, 2)
THIRD_DAY = date(2026, 9, 3)


@pytest.fixture
def session():
    engine = create_engine("sqlite://").execution_options(schema_translate_map={"education": None})
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            db.add(ScheduleGroup(source_id="101"))
            db.add_all(
                Offering(
                    id=offering_id,
                    curriculum_unit_id=uuid4(),
                    teacher_id=uuid4(),
                    period_id=PERIOD_ID,
                    group_id="101",
                )
                for offering_id in (OFFERING_ID, OTHER_OFFERING_ID, EMPTY_OFFERING_ID)
            )
            db.flush()
            db.add_all(
                Lesson(
                    id=UUID(int=lesson_id),
                    offering_id=OFFERING_ID,
                    date=day,
                    pair_number=pair,
                    lesson_type="lab",
                )
                for lesson_id, day, pair in (
                    (5, THIRD_DAY, 1),
                    (3, SECOND_DAY, 2),
                    (4, SECOND_DAY, 1),
                    (2, SECOND_DAY, 2),
                    (1, FIRST_DAY, 3),
                )
            )
            db.add(
                Lesson(offering_id=OTHER_OFFERING_ID, date=SECOND_DAY, pair_number=1, lesson_type="lecture")
            )
            db.commit()
            yield db
    finally:
        engine.dispose()


@pytest.fixture
def repository(session: Session) -> JournalRepository:
    db = AsyncMock(spec=AsyncSession)
    db.execute.side_effect = session.execute
    return JournalRepository(db)


@pytest.mark.parametrize(
    ("date_from", "date_to", "ids"),
    [
        (None, None, [1, 4, 2, 3, 5]),
        (SECOND_DAY, None, [4, 2, 3, 5]),
        (None, SECOND_DAY, [1, 4, 2, 3]),
        (SECOND_DAY, SECOND_DAY, [4, 2, 3]),
        (None, date(2026, 8, 31), []),
    ],
)
async def test_list_lessons_filters_and_order(repository, date_from, date_to, ids):
    rows = await repository.list_lessons(OFFERING_ID, date_from=date_from, date_to=date_to)

    assert [lesson.id for lesson, _ in rows] == [UUID(int=lesson_id) for lesson_id in ids]


async def test_list_lessons_for_empty_offering(repository):
    assert await repository.list_lessons(EMPTY_OFFERING_ID) == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [(None, False), ("draft", False), ("formed", False), ("closed", True), ("signed", True)],
)
async def test_list_lessons_uses_latest_statement_in_offering_period(repository, session, status, expected):
    session.add_all(
        [
            Statement(offering_id=OFFERING_ID, period_id=uuid4(), version=99, status="closed", rows=[]),
            Statement(
                offering_id=OTHER_OFFERING_ID, period_id=PERIOD_ID, version=99, status="closed", rows=[]
            ),
        ]
    )
    if status is not None:
        session.add_all(
            [
                Statement(offering_id=OFFERING_ID, period_id=PERIOD_ID, version=1, status="closed", rows=[]),
                Statement(offering_id=OFFERING_ID, period_id=PERIOD_ID, version=2, status=status, rows=[]),
            ]
        )
    session.commit()

    rows = await repository.list_lessons(OFFERING_ID)

    assert [closed for _, closed in rows] == [expected] * 5
