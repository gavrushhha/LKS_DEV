"""Проверки репозиторного чтения Т2 и маппинга ошибок в DictionaryRepository."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.models.schedule_dictionary import ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.repositories.dictionary_repository import DictionaryRepository
from app.repositories.lks_dictionaries import LksDictionarySource
from app.schemas.dictionaries import DictionarySearch


@pytest.fixture
def database():
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )
    for model in (ScheduleGroup, ScheduleRoom, ScheduleTeacher):
        model.__table__.create(engine)
    with Session(engine) as session:

        class Reader:
            async def scalars(self, statement):
                return session.scalars(statement)

        @asynccontextmanager
        async def open_session():
            yield Reader()

        yield session, Mock(side_effect=open_session)
    engine.dispose()


async def test_dictionary_is_bounded_in_single_query(database):
    db, sessions = database
    db.add_all(ScheduleGroup(source_id=str(i), title=f"Группа {i}") for i in range(1, 406))
    db.commit()
    result = await DictionaryRepository(LksDictionarySource(sessions)).list_items(
        "groups", DictionarySearch(q="Группа")
    )
    assert [item.id for item in result.items] == [str(i) for i in range(1, 21)]
    assert result.truncated
    assert all(item.source_system == "tandem" for item in result.items)
    assert all(item.code is None for item in result.items)
    sessions.assert_called_once()


@pytest.mark.parametrize(
    "kind,record,name",
    [
        ("groups", ScheduleGroup(source_id="1806179651563067007", title="ИОП-ИТ-24/1"), "ИОП-ИТ-24/1"),
        ("groups", ScheduleGroup(source_id="2", title=" ", short_title="ИОП-ИТ-24/2"), "ИОП-ИТ-24/2"),
        (
            "teachers",
            ScheduleTeacher(source_id="3", last_name=" Преподаватель ", first_name="Первый"),
            "Преподаватель Первый",
        ),
        ("rooms", ScheduleRoom(source_id="4", title="Аудитория 101", number="101"), "Аудитория 101"),
        ("rooms", ScheduleRoom(source_id="5", title=None, number="102"), "102"),
    ],
)
async def test_fields_and_ids_come_from_t2(database, kind, record, name):
    db, sessions = database
    db.add(record)
    db.commit()
    result = await DictionaryRepository(LksDictionarySource(sessions)).list_items(
        kind, DictionarySearch(q=name)
    )
    assert len(result.items) == 1
    assert result.items[0].id == record.source_id
    assert result.items[0].name == name


@pytest.mark.parametrize("kind", ["groups", "teachers", "rooms"])
async def test_empty_dictionary_is_successful(database, kind):
    _, sessions = database
    result = await DictionaryRepository(LksDictionarySource(sessions)).list_items(
        kind, DictionarySearch(q="X")
    )
    assert result.items == [] and not result.truncated


@pytest.mark.parametrize(
    "record,kind",
    [
        (ScheduleGroup(source_id="1"), "groups"),
        (ScheduleTeacher(source_id="2"), "teachers"),
        (ScheduleRoom(source_id="3"), "rooms"),
    ],
)
async def test_missing_name_is_not_replaced_by_invented_data(database, record, kind, monkeypatch):
    _, sessions = database
    monkeypatch.setattr(
        "app.repositories.lks_dictionaries.read_dictionary_records", AsyncMock(return_value=[record])
    )
    with pytest.raises(ApiError) as exc:
        await DictionaryRepository(LksDictionarySource(sessions)).list_items(kind, DictionarySearch(q="X"))
    assert exc.value.status_code == 503
    assert exc.value.code == "schedule_source_unavailable"


async def test_database_error_returns_schedule_source_unavailable(database, monkeypatch):
    _, sessions = database
    reader = AsyncMock(side_effect=OperationalError("read", {}, Exception("test")))
    monkeypatch.setattr("app.repositories.lks_dictionaries.read_dictionary_records", reader)
    with pytest.raises(ApiError) as exc:
        await DictionaryRepository(LksDictionarySource(sessions)).list_items(
            "groups", DictionarySearch(q="Группа")
        )
    assert exc.value.status_code == 503
    assert exc.value.code == "schedule_source_unavailable"
    reader.assert_awaited_once()


async def test_duplicate_ids_are_rejected(database, monkeypatch):
    _, sessions = database
    reader = AsyncMock(
        return_value=[
            ScheduleGroup(source_id="1", title="ИОП-ИТ-24/1"),
            ScheduleGroup(source_id="1", title="Дубль"),
        ]
    )
    monkeypatch.setattr("app.repositories.lks_dictionaries.read_dictionary_records", reader)
    with pytest.raises(ApiError) as exc:
        await DictionaryRepository(LksDictionarySource(sessions)).list_items(
            "groups", DictionarySearch(q="Группа")
        )
    assert exc.value.status_code == 503
    assert exc.value.code == "schedule_source_unavailable"


async def test_wrong_dictionary_record_is_not_returned(database, monkeypatch):
    _, sessions = database
    reader = AsyncMock(return_value=[ScheduleTeacher(source_id="1", last_name="Тест")])
    monkeypatch.setattr("app.repositories.lks_dictionaries.read_dictionary_records", reader)
    with pytest.raises(ApiError) as exc:
        await DictionaryRepository(LksDictionarySource(sessions)).list_items(
            "groups", DictionarySearch(q="Группа")
        )
    assert exc.value.status_code == 503
    assert exc.value.code == "schedule_source_unavailable"


async def test_slow_database_returns_controlled_timeout(database, monkeypatch):
    _, sessions = database

    async def slow_read(*args, **kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr("app.repositories.lks_dictionaries.read_dictionary_records", slow_read)
    with pytest.raises(ApiError) as exc:
        await DictionaryRepository(LksDictionarySource(sessions, timeout_seconds=0.01)).list_items(
            "groups", DictionarySearch(q="Группа")
        )
    assert exc.value.status_code == 503
    assert exc.value.code == "schedule_source_unavailable"
