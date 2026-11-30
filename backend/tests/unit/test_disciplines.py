"""T5.2: HTTP-тесты поиска дисциплин."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient
from sqlalchemy import create_engine, delete, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.deps import User, get_current_user
from app.core.discipline_deps import get_discipline_service
from app.core.errors import ApiError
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
        {"q": "мат\x00ематика"},
        {"limit": 0},
        {"limit": 201},
        {"limit": "1.5"},
        {"limit": "true"},
        {"after_id": "bad"},
        {"after_id": "0"},
        {"after_id": "01"},
        {"after_id": "١"},
        {"after_id": "1\n"},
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


@pytest.mark.parametrize("user_code", [None, "", " \t\n ", "\u00a0", "\u2003", "\u3000"])
async def test_number_is_code_when_user_code_is_empty(client, discipline_database, user_code):
    """Найти фактический код DEV-копии Т2 при незаполненном user_code."""
    db, _ = discipline_database
    db.add(
        ScheduleDiscipline(
            source_id="10", title="Реальные данные Т2", number="NUMBER-42", user_code=user_code
        )
    )
    db.commit()
    response = await client.get("/api/v1/dictionaries/disciplines", params={"q": "  number-4  "})
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["id"] == "10"
    assert response.json()[0]["code"] == "NUMBER-42"
    assert response.json()[0]["extra"] == {}
    assert response.json()[0]["source_system"] == "tandem"


async def test_explicit_user_code_has_priority_over_number(client, discipline_database):
    """Искать по тому же коду, который показан пользователю в ответе."""
    db, _ = discipline_database
    db.add(
        ScheduleDiscipline(source_id="10", title="Дисциплина", number="hidden-number", user_code=" visible ")
    )
    db.commit()
    found = await client.get("/api/v1/dictionaries/disciplines", params={"q": "VISIBLE"})
    assert found.json()[0]["code"] == "visible"
    assert found.json()[0]["extra"] == {}
    hidden = await client.get("/api/v1/dictionaries/disciplines", params={"q": "hidden-number"})
    assert hidden.json() == []


@pytest.mark.parametrize("number", [None, "", " \t ", "\u00a0\u2003"])
async def test_blank_codes_are_omitted(client, discipline_database, number):
    """Не отдавать пустой code, в том числе при неразрывных пробелах в данных Т2."""
    db, _ = discipline_database
    db.add(ScheduleDiscipline(source_id="10", title="Без настоящего кода", user_code="\u00a0", number=number))
    db.commit()
    response = await client.get("/api/v1/dictionaries/disciplines", params={"q": "Без настоящего кода"})
    assert response.status_code == 200
    assert len(response.json()) == 1 and "code" not in response.json()[0]


@pytest.mark.parametrize("symbol", ["%", "_", "/", "\\"])
async def test_literal_symbols_find_only_matching_record(client, discipline_database, symbol):
    """Проверить не только отсутствие инъекции, но и успешный поиск буквальных спецсимволов."""
    db, _ = discipline_database
    db.add_all(
        ScheduleDiscipline(source_id=str(10 + i), title=f"Пример {i}", number=f"A{char}B")
        for i, char in enumerate(["%", "_", "/", "\\"])
    )
    db.commit()
    response = await client.get("/api/v1/dictionaries/disciplines", params={"q": symbol})
    assert response.status_code == 200
    assert [row["code"] for row in response.json()] == [f"A{symbol}B"]


async def test_filtered_pagination_reads_every_match_once(client, discipline_database):
    """Прочитать все найденные записи через несколько страниц без пропусков и повторов."""
    db, _ = discipline_database
    db.add_all(
        ScheduleDiscipline(source_id=str(i), title=f"needle {i}", number=str(i)) for i in range(100, 151)
    )
    db.commit()
    seen = []
    cursor = None
    while True:
        params = {"q": "needle", "limit": "13"}
        if cursor is not None:
            params["after_id"] = cursor
        response = await client.get("/api/v1/dictionaries/disciplines", params=params)
        assert response.status_code == 200
        assert len(response.json()) <= 13
        seen.extend(row["id"] for row in response.json())
        cursor = response.headers.get("X-Next-Cursor")
        if cursor is None:
            break
    assert seen == [str(i) for i in range(100, 151)]


async def test_empty_source_returns_empty_page(client, discipline_database):
    """Считать пустую таблицу успешной выборкой, а не ошибкой подключения."""
    db, _ = discipline_database
    db.execute(delete(ScheduleDiscipline))
    db.commit()
    response = await client.get("/api/v1/dictionaries/disciplines")
    assert response.status_code == 200 and response.json() == []
    assert "X-Next-Cursor" not in response.headers


@pytest.mark.parametrize(
    "failure",
    [
        OperationalError("query", {}, Exception("private detail")),
        ConnectionRefusedError("private detail"),
        TimeoutError("private detail"),
    ],
)
async def test_database_errors_are_controlled(client, discipline_database, failure):
    """Вернуть 503 problem+json без подробностей БД при отказе источника."""
    _, session = discipline_database
    session.scalars.side_effect = failure
    response = await client.get("/api/v1/dictionaries/disciplines")
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    assert response.json()["trace_id"]
    assert "private detail" not in response.text


async def test_source_timeout_is_bounded(client, discipline_database, monkeypatch):
    """Ограничить ожидание БД переданным таймаутом чтения справочников."""
    _, session = discipline_database

    async def slow_read(statement):
        await asyncio.sleep(1)

    session.scalars.side_effect = slow_read
    service = DisciplineService(DisciplineRepository(session, timeout_seconds=0.01))
    monkeypatch.setitem(app.dependency_overrides, get_discipline_service, lambda: service)
    response = await client.get("/api/v1/dictionaries/disciplines")
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"


@pytest.mark.parametrize("title", [None, "", " \t "])
async def test_missing_name_does_not_return_partial_page(client, discipline_database, title):
    """Не выдавать неполный успешный ответ, если обязательные данные источника повреждены."""
    db, _ = discipline_database
    db.add(ScheduleDiscipline(source_id="10", title=title, number="CODE"))
    db.commit()
    response = await client.get("/api/v1/dictionaries/disciplines")
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"


@pytest.mark.parametrize("params", [{"limit": 1.5}, {"limit": "1"}, {"after_id": 1}, {"after_id": "01"}])
async def test_service_rejects_invalid_types_before_repository(discipline_database, params):
    """Сохранить валидацию при вызове сервиса вне HTTP без TypeError и обращения к БД."""
    _, session = discipline_database
    service = DisciplineService(DisciplineRepository(session))
    with pytest.raises(ApiError) as error:
        await service.list_items(**params)
    assert error.value.status_code == 400
    session.scalars.assert_not_awaited()


async def test_maximum_source_id_and_cursor_end(client, discipline_database):
    """Прочитать предельный ID bigint и завершить страницу без переполнения курсора."""
    db, _ = discipline_database
    maximum = str(2**63 - 1)
    db.add(ScheduleDiscipline(source_id=maximum, title="Последняя дисциплина"))
    db.commit()
    response = await client.get("/api/v1/dictionaries/disciplines", params={"after_id": "3", "limit": 1})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [maximum]
    assert "X-Next-Cursor" not in response.headers
    end = await client.get("/api/v1/dictionaries/disciplines", params={"after_id": maximum})
    assert end.status_code == 200 and end.json() == []


async def test_maximum_query_length_is_accepted(client, discipline_database):
    """Не отклонять допустимые 200 символов на границе ограничения q."""
    _, session = discipline_database
    response = await client.get("/api/v1/dictionaries/disciplines", params={"q": "я" * 200})
    assert response.status_code == 200 and response.json() == []
    session.scalars.assert_awaited_once()
