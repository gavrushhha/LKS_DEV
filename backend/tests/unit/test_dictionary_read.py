"""Проверки поиска по записям локальных справочников."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.repositories.dictionary_read import (
    read_dictionary_item,
    read_dictionary_records,
)
from app.schemas.dictionaries import DictionarySearch


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )
    for model in (ScheduleGroup, ScheduleRoom, ScheduleTeacher, ScheduleDiscipline):
        model.__table__.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


class Adapter:
    def __init__(self, session):
        self.session = session

    async def scalars(self, statement):
        return self.session.scalars(statement)

    async def get(self, model, source_id):
        return self.session.get(model, source_id)


async def test_search_sorts_numeric_ids_and_fetches_one_extra(db):
    """Ограничить совпадения после фильтрации и сортировки, сохранив одну дополнительную строку."""
    db.add_all(ScheduleGroup(source_id=str(i), title="Искомая") for i in [30, 10, 2, 40])
    db.add(ScheduleGroup(source_id="1", title="Другая"))
    db.commit()
    rows = await read_dictionary_records(Adapter(db), "group", DictionarySearch(q="ском", limit=2))
    assert [row.source_id for row in rows] == ["2", "10", "30"]


async def test_find_dictionary_item_or_missing(db):
    db.add(ScheduleRoom(source_id="12", number="101"))
    db.commit()
    room = await read_dictionary_item(Adapter(db), "room", "12")
    assert room is not None and room.number == "101"
    assert await read_dictionary_item(Adapter(db), "room", "13") is None
