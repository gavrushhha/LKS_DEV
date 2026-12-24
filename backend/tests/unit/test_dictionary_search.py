"""Единый сценарий поиска по пяти каталогам через HTTP, SQL и кэш."""

from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.core.deps import User, get_current_user
from app.core.dictionary_deps import get_dictionary_service
from app.core.discipline_deps import get_discipline_service
from app.core.grading_scale_deps import get_grading_scale_service
from app.main import app
from app.models.grading_management import GradingScaleVersion
from app.models.grading_scale import GradingScale
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.repositories.dictionary_repository import DictionaryRepository
from app.repositories.discipline_repository import DisciplineRepository
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.repositories.lks_dictionaries import LksDictionarySource
from app.services.dictionary_service import DictionaryService
from app.services.discipline_service import DisciplineService
from app.services.grading_scale_service import GradingScaleService

_CACHED = ("groups", "teachers", "rooms")
_SYMBOLS = ("%", "_", "/", "\\")


@pytest.fixture
def catalogs(monkeypatch):
    """Подключить локальные таблицы и запоминающий ответы кэш без внешних сервисов."""
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )

    @event.listens_for(engine, "connect")
    def unicode_lower(connection, record):
        connection.create_function("lower", 1, lambda value: value.lower() if value is not None else None)

    for model in (
        ScheduleGroup,
        ScheduleTeacher,
        ScheduleRoom,
        ScheduleDiscipline,
        GradingScale,
        GradingScaleVersion,
    ):
        model.__table__.create(engine)
    with Session(engine) as db:
        for i in range(21, 0, -1):
            # У первых двадцати одинаковое имя. Для шкал последняя запись идёт первой по названию.
            name = "Ёж Общий" if i < 21 else "1 Ёж"
            db.add_all(
                [
                    ScheduleGroup(source_id=str(i), title=name, short_title=name, archived=True),
                    ScheduleTeacher(
                        source_id=str(i), last_name=" " + name, removal_date=datetime(2020, 1, 1)
                    ),
                    ScheduleRoom(source_id=str(i), title=name, number=name),
                    ScheduleDiscipline(source_id=str(i), title=name, user_code=name),
                    GradingScale(id=UUID(int=i), name=name, values=["Скрыто"]),
                ]
            )
        for i, symbol in enumerate((*_SYMBOLS, "Ю" * 200), 22):
            db.add_all(
                [
                    ScheduleGroup(source_id=str(i), title="Группа", short_title=symbol),
                    ScheduleTeacher(
                        source_id=str(i),
                        last_name="Часть\t",
                        first_name=" \u2003 ",
                        middle_name=" " + symbol,
                        role_guid="Скрыто",
                    ),
                    ScheduleRoom(
                        source_id=str(i), title="Аудитория", number=symbol, building_source_id="Скрыто"
                    ),
                    ScheduleDiscipline(source_id=str(i), title="Урок", user_code=symbol, number="Скрыто"),
                    GradingScale(id=UUID(int=i), name=symbol, values=["Скрыто"]),
                ]
            )
        db.add(GradingScale(id=UUID(int=27), name="Ёж Общий", values=["Скрыто"]))
        db.add(
            GradingScaleVersion(
                scale_id=UUID(int=27),
                family_id=UUID(int=27),
                version=1,
                archived=True,
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
        session = Mock(scalars=AsyncMock(side_effect=db.scalars))
        cache = {}

        async def write(key, payload, ttl):
            cache[key] = payload

        storage = Mock(read=AsyncMock(side_effect=cache.get), write=write)
        source = LksDictionarySource(lambda: nullcontext(session))
        service = DictionaryService(DictionaryRepository(source), storage, 60, source_system="tandem")
        monkeypatch.setitem(app.dependency_overrides, get_dictionary_service, lambda: service)
        monkeypatch.setitem(
            app.dependency_overrides,
            get_discipline_service,
            lambda: DisciplineService(DisciplineRepository(session)),
        )
        monkeypatch.setitem(
            app.dependency_overrides,
            get_grading_scale_service,
            lambda: GradingScaleService(GradingScaleRepository(session)),
        )
        yield session, storage, cache
    engine.dispose()


@pytest.mark.parametrize("kind", (*_CACHED, "disciplines", "grading-scales"))
async def test_literal_bounded_search(client, monkeypatch, catalogs, kind):
    """Проверить отбор, порядок, отсечение, кэш и повторную авторизацию."""
    session, storage, cache = catalogs
    url = f"/api/v1/dictionaries/{kind}"
    headers = {"Authorization": "Bearer test"}
    first = list(range(1, 21))
    ordered = [21, *first] if kind == "grading-scales" else [*first, 21]
    for query, limit, ids in [
        ("Скрыто", None, []),
        ("ОбЩиЙ", None, first),
        ("ё", None, ordered),
        ("ё", 1, ordered),
        ("ё", 20, ordered),
        ("ю" * 200, None, [26]),
        *((char, None, [i]) for i, char in enumerate(_SYMBOLS, 22)),
    ]:
        size = limit or 20
        for value in (f"\t{query} \u2003", query):
            params = {"q": value}
            if limit is not None:
                params["limit"] = limit
            calls = session.scalars.await_count
            response = await client.get(url, params=params, headers=headers)
            assert response.status_code == 200
            assert response.headers["X-Results-Truncated"] == ("true" if len(ids) > size else "false")
            assert "X-Next-Cursor" not in response.headers
            assert [item["id"] for item in response.json()] == [
                str(UUID(int=i)) if kind == "grading-scales" else str(i) for i in ids[:size]
            ]
            if kind in _CACHED and (value == query or limit == 20):
                assert session.scalars.await_count == calls
            else:
                statement = session.scalars.await_args.args[0]
                assert statement.compile().params["param_1"] == size + 1
    assert all("ОбЩиЙ" not in key and "Скрыто" not in key for key in cache)
    if kind == "teachers":
        response = await client.get(url, params={"q": "сТЬ %"}, headers=headers)
        assert [item["name"] for item in response.json()] == ["Часть %"]
    reads = storage.read.await_count
    assert (await client.get(url, params={"q": "ё"})).status_code == 401
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("test", "test", ("parent",)))
    assert (await client.get(url, params={"q": "ё"}, headers=headers)).status_code == 403
    assert storage.read.await_count == reads
