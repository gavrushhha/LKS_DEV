"""Выборка дисциплин журнала и заполнение ссылок из справочников."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models.base import Base
from app.models.grading_scale import GradingScale
from app.models.journal import Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher
from app.repositories.journal_repository import JournalRepository, OfferingReadScope
from app.schemas.common import Ref


@pytest.fixture
def journal():
    engine = create_engine("sqlite://").execution_options(schema_translate_map={"education": None})
    try:
        Base.metadata.create_all(engine)
        with Session(engine, expire_on_commit=False) as session:
            scale = GradingScale(id=uuid4(), name="Пятибалльная", values=["2", "3", "4", "5"])
            first = Offering(
                curriculum_unit_id=uuid4(),
                teacher_id=uuid4(),
                group_id="101",
                period_id=uuid4(),
                grading_scale_id=scale.id,
            )
            second = Offering(
                curriculum_unit_id=uuid4(), teacher_id=uuid4(), group_id="202", period_id=uuid4()
            )
            session.add_all(
                [
                    ScheduleGroup(source_id="101", title=" ", short_title="ИТ-101"),
                    ScheduleGroup(source_id="202"),
                    ScheduleDiscipline(
                        source_id="11", title="Математика", source_guid=str(first.curriculum_unit_id)
                    ),
                    ScheduleDiscipline(
                        source_id="21", title="Дубликат", source_guid=str(first.curriculum_unit_id).upper()
                    ),
                    ScheduleTeacher(
                        source_id="12",
                        role_guid=str(first.teacher_id).upper(),
                        first_name=" Анна ",
                        last_name="Иванова",
                    ),
                    scale,
                    first,
                    second,
                ]
            )
            session.commit()
            db = AsyncMock(spec=AsyncSession)
            db.execute.side_effect = session.execute
            yield JournalRepository(db), first, second
    finally:
        engine.dispose()


async def test_offering_uses_dictionary_names_and_identifier_fallback(journal):
    repository, first, second = journal
    items = await repository.list_offerings(OfferingReadScope(unrestricted=True))
    assert len(items) == 2
    assert [item.id for item in items] == sorted((first.id, second.id))
    confirmed = next(item for item in items if item.id == first.id)
    assert confirmed.discipline == Ref(id="11", name="Математика")
    assert confirmed.group == Ref(id="101", name="ИТ-101")
    assert confirmed.teacher == Ref(id=str(first.teacher_id), name="Иванова Анна")
    assert confirmed.period == Ref(id=str(first.period_id), name=str(first.period_id))
    assert confirmed.grading_scale_id == first.grading_scale_id

    fallback = next(item for item in items if item.id == second.id)
    assert fallback.group == Ref(id="202", name="202")
    assert fallback.discipline.name == str(second.curriculum_unit_id)
    assert fallback.teacher.name == str(second.teacher_id)
    assert "grading_scale_id" not in fallback.model_dump(exclude_unset=True)


async def test_offering_filters_can_only_narrow_scope(journal):
    repository, first, second = journal
    teacher_scope = OfferingReadScope(teacher_id=first.teacher_id)
    assert await repository.list_offerings(OfferingReadScope()) == []
    assert [item.id for item in await repository.list_offerings(teacher_scope)] == [first.id]
    assert await repository.list_offerings(teacher_scope, teacher_id=second.teacher_id) == []

    group_scope = OfferingReadScope(group_ids=frozenset({"202"}))
    items = await repository.list_offerings(
        group_scope, group_id=second.group_id, teacher_id=second.teacher_id, period_id=second.period_id
    )
    assert [item.id for item in items] == [second.id]
    assert await repository.list_offerings(group_scope, period_id=first.period_id) == []
