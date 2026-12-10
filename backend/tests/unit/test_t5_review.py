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
from app.schemas.dictionaries import DictionaryItem, DictionaryPage
from app.services.dictionary_service import DictionaryService
from app.services.discipline_service import DisciplineService
from app.services.grading_scale_service import GradingScaleService

ENDPOINTS = ("groups", "teachers", "rooms", "disciplines", "grading-scales")
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
def services(monkeypatch):
    """Подменить все сервисы, чтобы проверка прав не зависела от внешних систем."""
    dictionaries = Mock(spec=DictionaryService)
    dictionaries.list_items = AsyncMock(return_value=[])
    disciplines = Mock(spec=DisciplineService)
    disciplines.list_items = AsyncMock(return_value=DictionaryPage(items=[]))
    scales = Mock(spec=GradingScaleService)
    scales.list_scales = AsyncMock(return_value=[])
    monkeypatch.setitem(app.dependency_overrides, get_dictionary_service, lambda: dictionaries)
    monkeypatch.setitem(app.dependency_overrides, get_discipline_service, lambda: disciplines)
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: scales)
    return dictionaries.list_items, disciplines.list_items, scales.list_scales


@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_all_five_dictionaries_require_token(client, services, endpoint):
    """Вернуть 401 на каждом маршруте до чтения сервиса."""
    response = await client.get(f"/api/v1/dictionaries/{endpoint}")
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
    response = await client.get(f"/api/v1/dictionaries/{endpoint}")
    assert response.status_code == 403
    assert response.json()["code"] == "insufficient_scope"
    for operation in services:
        operation.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("role", ["student", "teacher", "methodist", "curator", "admin"])
async def test_allowed_roles_can_read_every_dictionary(client, services, monkeypatch, endpoint, role):
    """Разрешить чтение всем пяти ролям из матрицы прав ТЗ."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("test", "test", (role,)))
    response = await client.get(f"/api/v1/dictionaries/{endpoint}")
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
            if endpoint != "disciplines":
                assert "400" not in operation["responses"]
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

        parameters = {
            item["name"]: item
            for item in actual["paths"]["/api/v1/dictionaries/disciplines"]["get"]["parameters"]
        }
        expected_parameters = {
            item["name"]: item
            for item in contract["paths"]["/api/v1/dictionaries/disciplines"]["get"]["parameters"]
        }
        search_responses = actual["paths"]["/api/v1/dictionaries/disciplines"]["get"]["responses"]
        assert "400" in search_responses and "422" not in search_responses
        assert set(search_responses["200"]["headers"]) == set(
            expected_search_headers := contract["paths"]["/api/v1/dictionaries/disciplines"]["get"][
                "responses"
            ]["200"]["headers"]
        )
        assert "X-Next-Cursor" in expected_search_headers
        for name in ("q", "limit", "after_id"):
            assert name in parameters and name in expected_parameters
        assert any(item.get("maxLength") == 200 for item in parameters["q"]["schema"]["anyOf"])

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
    repository.page = AsyncMock(return_value=DictionaryPage(items=[item]))
    logger = Mock()
    monkeypatch.setattr("app.services.discipline_service.logger", logger)
    result = await DisciplineService(repository).list_items("  sensitive query  ")
    assert result.items[0].source_system == "test-source"
    repository.page.assert_awaited_once_with("sensitive query", after_id=None, limit=50)
    logger.info.assert_called_once()
    assert logger.info.call_args.args == ("discipline_search_completed",)
    assert "sensitive" not in str(logger.info.call_args)
