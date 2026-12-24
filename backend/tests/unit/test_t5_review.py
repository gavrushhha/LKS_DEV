"""Проверки требований ревью Т5: права, DI, OpenAPI и безопасные логи."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from app.core.deps import User, get_current_user
from app.core.dictionary_deps import get_dictionary_service
from app.core.discipline_deps import get_discipline_service
from app.core.grading_scale_deps import get_grading_scale_service
from app.main import app
from app.schemas.dictionaries import DictionaryItem, DictionaryResult, DictionarySearch
from app.services.dictionary_service import DictionaryService
from app.services.discipline_service import DisciplineService
from app.services.grading_scale_service import GradingScaleService

ENDPOINTS = ("groups", "teachers", "rooms", "disciplines", "grading-scales")
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
def services(monkeypatch):
    """Подменить все сервисы, чтобы проверка прав не зависела от внешних систем."""
    dictionaries = Mock(spec=DictionaryService)
    dictionaries.list_items = AsyncMock(return_value=DictionaryResult(items=[], truncated=False))
    disciplines = Mock(spec=DisciplineService)
    disciplines.list_items = AsyncMock(return_value=DictionaryResult(items=[], truncated=False))
    scales = Mock(spec=GradingScaleService)
    scales.list_scales = AsyncMock(return_value=DictionaryResult(items=[], truncated=False))
    monkeypatch.setitem(app.dependency_overrides, get_dictionary_service, lambda: dictionaries)
    monkeypatch.setitem(app.dependency_overrides, get_discipline_service, lambda: disciplines)
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: scales)
    return dictionaries.list_items, disciplines.list_items, scales.list_scales


@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_all_five_dictionaries_require_token(client, services, endpoint):
    """Вернуть 401 на каждом маршруте до чтения сервиса."""
    response = await client.get(f"/api/v1/dictionaries/{endpoint}", params={"q": "Слово"})
    assert response.status_code == 401
    assert response.json()["trace_id"]
    for operation in services:
        operation.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_parent_is_forbidden_before_source_read(client, services, monkeypatch, endpoint):
    """Вернуть 403 для parent на всех пяти маршрутах."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("parent", "parent", ("parent",))
    )
    response = await client.get(f"/api/v1/dictionaries/{endpoint}", params={"q": "Слово"})
    assert response.status_code == 403
    assert response.json()["code"] == "insufficient_scope"
    for operation in services:
        operation.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("role", ["student", "teacher", "methodist", "curator", "admin"])
async def test_allowed_roles_can_read_every_dictionary(client, services, monkeypatch, endpoint, role):
    """Разрешить чтение всем пяти ролям из матрицы прав ТЗ."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("test", "test", (role,)))
    response = await client.get(f"/api/v1/dictionaries/{endpoint}", params={"q": "Слово"})
    assert response.status_code == 200
    assert response.json() == []


def test_all_five_routes_match_reference_contract():
    """Сверить operationId, Bearer и схемы ответов всех пяти маршрутов с обеими спеками."""
    actual = app.openapi()
    for path in (
        BACKEND / "openapi/openapi.yaml",
        BACKEND.parent / "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    ):
        contract = yaml.safe_load(path.read_text(encoding="utf-8"))
        for endpoint in ENDPOINTS:
            route = f"/api/v1/dictionaries/{endpoint}"
            expected = contract["paths"][route]["get"]
            operation = actual["paths"][route]["get"]
            assert operation["operationId"] == expected["operationId"]
            assert {"bearerAuth": []} in operation["security"]
            actual_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
            expected_schema = expected["responses"]["200"]["content"]["application/json"]["schema"]
            assert actual_schema["type"] == expected_schema["type"] == "array"
            assert actual_schema["items"]["$ref"] == expected_schema["items"]["$ref"]
            assert set(operation["responses"]) == set(expected["responses"])
            assert actual_schema["maxItems"] == expected_schema["maxItems"] == 20
            for spec in (operation, expected):
                assert "400" in spec["responses"] and "422" not in spec["responses"]
                headers = spec["responses"]["200"]["headers"]
                assert set(headers) == {"X-Results-Truncated"}
                assert headers["X-Results-Truncated"]["schema"]["type"] == "boolean"
                assert headers["X-Results-Truncated"]["required"]
                params = {item["name"]: item for item in spec["parameters"]}
                assert set(params) == {"q", "limit"}
                assert params["q"]["required"]
                assert params["q"]["schema"]["minLength"] == 1
                assert params["q"]["schema"]["maxLength"] == 200
                limit = params["limit"]["schema"]
                assert (limit["minimum"], limit["maximum"], limit["default"]) == (1, 20, 20)
            for status, resp in operation["responses"].items():
                if status != "200":
                    assert "application/problem+json" in resp["content"]

        for path_item in actual["paths"].values():
            for op_data in path_item.values():
                if isinstance(op_data, dict):
                    response_422 = op_data.get("responses", {}).get("422", {})
                    assert "application/json" not in response_422.get("content", {})

        code = contract["components"]["schemas"]["DictionaryItem"]["properties"]["code"]
        actual_code = actual["components"]["schemas"]["DictionaryItem"]["properties"]["code"]
        assert code["type"] == actual_code["type"] == "string"
        assert not code.get("nullable", False)
        assert "anyOf" not in actual_code
        assert "code" not in actual["components"]["schemas"]["DictionaryItem"]["required"]

        schemas = actual["components"]["schemas"]
        assert set(schemas["DictionaryItem"]["required"]) == {"id", "name", "source_system"}
        assert set(schemas["GradingScale"]["required"]) == {"id", "name", "values"}
        assert set(schemas["BrsThreshold"]["required"]) == {"min_points", "grade"}

        expected_id_pattern = contract["components"]["schemas"]["DictionaryItem"]["properties"]["id"][
            "pattern"
        ]
        assert contract["components"]["schemas"]["Ref"]["properties"]["id"]["pattern"] == expected_id_pattern
        schedule_params = {
            item["name"]: item for item in contract["paths"]["/api/v1/schedule"]["get"]["parameters"]
        }
        for name in ("group_id", "teacher_id", "room_id"):
            assert schedule_params[name]["schema"]["pattern"] == expected_id_pattern
        occupancy_params = {
            item["name"]: item
            for item in contract["paths"]["/api/v1/schedule/rooms/{room_id}/occupancy"]["get"]["parameters"]
        }
        assert occupancy_params["room_id"]["schema"]["pattern"] == expected_id_pattern

        for scale_schema in (
            schemas["GradingScale"],
            contract["components"]["schemas"]["GradingScale"],
        ):
            for name in ("pass_value", "brs_thresholds"):
                assert "nullable" not in scale_schema["properties"][name]
                assert {"type": "null"} in scale_schema["properties"][name]["anyOf"]


async def test_service_preserves_source_and_does_not_log_query(monkeypatch):
    """Не подменять происхождение данных и не писать поисковую строку в логи."""
    item = DictionaryItem(id="1", name="Название", source_system="test-source")
    repository = Mock()
    repository.search = AsyncMock(return_value=DictionaryResult(items=[item], truncated=False))
    logger = Mock()
    monkeypatch.setattr("app.services.discipline_service.logger", logger)
    result = await DisciplineService(repository).list_items(DictionarySearch(q="  sensitive query  "))
    assert result.items[0].source_system == "test-source"
    repository.search.assert_awaited_once_with(DictionarySearch(q="sensitive query"))
    logger.info.assert_called_once()
    assert logger.info.call_args.args == ("discipline_search_completed",)
    assert "sensitive" not in str(logger.info.call_args)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "params,field",
    [
        ({}, "q"),
        ({"q": ""}, "q"),
        ({"q": " \t\u2003 "}, "q"),
        ({"q": "x\x00y"}, "q"),
        ({"q": "я" * 201}, "q"),
        ({"q": ["x", "y"]}, "q"),
        ({"q": "x", "limit": [1, 2]}, "limit"),
        *(({"q": "x", "limit": value}, "limit") for value in ("", 0, 21, "1.0", "1.5", "abc")),
        *(({"q": "x", name: ""}, name) for name in ("page", "cursor", "offset", "after_id")),
    ],
)
async def test_invalid_parameters_rejected_before_service(
    client, services, monkeypatch, endpoint, params, field
):
    """Отклонить некорректные параметры всех справочников до чтения источника."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("test", "test", ("teacher",))
    )
    response = await client.get(f"/api/v1/dictionaries/{endpoint}", params=params)
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "validation_error"
    assert response.json()["errors"][0]["field"] == f"query.{field}"
    for operation in services:
        operation.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("query", ["q=%FF", "%71=%FF", "q=%C3%28", "q=%D1"])
async def test_invalid_utf8_query_rejected_before_service(client, services, endpoint, query):
    """Отклонить повреждённую строку до поиска по подставленному символу замены."""
    response = await client.get(
        f"/api/v1/dictionaries/{endpoint}?{query}", headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "validation_error"
    assert response.json()["errors"][0]["field"] == "query.q"
    for operation in services:
        operation.assert_not_awaited()


@pytest.mark.parametrize(
    "query, expected",
    [
        ("q=%EF%BF%BD", "\ufffd"),
        ("q=%25", "%"),
        ("q=%", "%"),
        ("q=%25FF", "%FF"),
        ("q=%D0%AF", "Я"),
        ("q=ok&ignore=%FF", "ok"),
    ],
)
async def test_valid_query_uses_single_decoding(client, services, query, expected):
    """Разрешить буквальный символ замены и проценты, проверяя кодировку только у q."""
    response = await client.get(
        f"/api/v1/dictionaries/groups?{query}", headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 200
    services[0].assert_awaited_once_with("groups", DictionarySearch(q=expected))
