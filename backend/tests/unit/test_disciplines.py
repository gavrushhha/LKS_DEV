"""T5.2: HTTP-тесты поиска дисциплин."""

from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient
from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.deps import User, get_current_user
from app.core.discipline_deps import get_discipline_service
from app.main import app
from app.models.schedule_dictionary import ScheduleDiscipline
from app.repositories.discipline_repository import DisciplineRepository
from app.services.discipline_service import DisciplineService
from app.source.mock.disciplines import MOCK_DISCIPLINES


@pytest.fixture(autouse=True)
def discipline_database(monkeypatch):
    """Подставить локальную тестовую БД, сохранив настоящий SQL-поиск Т2."""
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )

    @event.listens_for(engine, "connect")
    def unicode_lower(connection, record):
        connection.create_function("lower", 1, lambda value: value.lower() if value is not None else None)

    ScheduleDiscipline.__table__.create(engine)
    with Session(engine) as db:
        db.add_all(
            ScheduleDiscipline(source_id=item.id, title=item.name, user_code=item.code)
            for item in MOCK_DISCIPLINES
        )
        db.commit()
        session = Mock(spec=AsyncSession)
        session.scalars = AsyncMock(side_effect=db.scalars)
        service = DisciplineService(DisciplineRepository(session))
        monkeypatch.setitem(app.dependency_overrides, get_discipline_service, lambda: service)
        monkeypatch.setitem(
            app.dependency_overrides, get_current_user, lambda: User("test", "test", ("teacher",))
        )
        yield db, session
    engine.dispose()


@pytest.mark.parametrize("q", ["  it-01  ", "  t-0  "])
async def test_disciplines_search_by_code(client: AsyncClient, q: str) -> None:
    """Найти буквальную подстроку кода в БД без учёта регистра."""
    response = await client.get(
        "/api/v1/dictionaries/disciplines",
        params={"q": q},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == [
        {
            "id": "2",
            "name": "Математика",
            "code": "IT-01",
            "source_system": "tandem",
            "extra": {},
        }
    ]


async def test_disciplines_search_by_name_without_code(client: AsyncClient) -> None:
    """Найти название при отсутствии кода."""
    response = await client.get(
        "/api/v1/dictionaries/disciplines",
        params={"q": "  ИСТ  "},
    )

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "1",
            "name": "История",
            "source_system": "tandem",
            "extra": {},
        }
    ]


@pytest.mark.parametrize("q", [None, "", "   "])
async def test_disciplines_empty_query_returns_all(client: AsyncClient, q: str | None) -> None:
    """Получить первую страницу без поискового фильтра."""
    if q is None:
        response = await client.get("/api/v1/dictionaries/disciplines")
    else:
        response = await client.get(
            "/api/v1/dictionaries/disciplines",
            params={"q": q},
        )

    assert response.status_code == 200
    assert [item["name"] for item in response.json()] == [
        "История",
        "Математика",
        "Основы IT",
    ]


async def test_disciplines_search_without_matches(client: AsyncClient) -> None:
    """Вернуть пустой массив, если совпадений нет."""
    response = await client.get(
        "/api/v1/dictionaries/disciplines",
        params={"q": "несуществующая дисциплина"},
    )

    assert response.status_code == 200
    assert response.json() == []


async def test_search_is_bounded_and_next_page_uses_t2_cursor(client, discipline_database):
    """Прочитать ограниченные страницы без пропусков и полной выгрузки БД."""
    _, session = discipline_database
    first = await client.get("/api/v1/dictionaries/disciplines", params={"limit": 2})
    assert first.status_code == 200
    assert [item["id"] for item in first.json()] == ["1", "2"]
    assert first.headers["X-Next-Cursor"] == "2"
    statement = session.scalars.await_args.args[0]
    assert statement.compile().params["param_1"] == 3
    second = await client.get("/api/v1/dictionaries/disciplines", params={"limit": 2, "after_id": "2"})
    assert [item["id"] for item in second.json()] == ["3"]
    assert "X-Next-Cursor" not in second.headers


@pytest.mark.parametrize(
    "params",
    [
        {"q": "x" * 201},
        {"limit": 0},
        {"limit": 201},
        {"after_id": "bad"},
        {"after_id": "9223372036854775808"},
    ],
)
async def test_invalid_search_does_not_read_database(client, discipline_database, params):
    """Отклонить мусорный ввод до чтения БД с кодом validation_error."""
    _, session = discipline_database
    response = await client.get("/api/v1/dictionaries/disciplines", params=params)
    assert response.status_code == 400
    assert response.json()["code"] == "validation_error"
    session.scalars.assert_not_awaited()


@pytest.mark.parametrize("query", ["%", "_", "' OR 1=1 --"])
async def test_sql_metacharacters_are_literal_search(client, query):
    """Не трактовать спецсимволы как шаблон или SQL-код."""
    response = await client.get("/api/v1/dictionaries/disciplines", params={"q": query})
    assert response.status_code == 200
    assert response.json() == []
