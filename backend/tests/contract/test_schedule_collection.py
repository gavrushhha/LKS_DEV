"""Контракт и HTTP-сценарии коллекции расписания T4.1."""

from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from httpx import AsyncClient
from jsonschema import Draft202012Validator, FormatChecker

from app.core.config import settings
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_deps import get_schedule_service
from app.main import app
from app.schemas.schedule import ScheduleList
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_fallback import ScheduleSnapshotStore
from app.services.schedule_service import ScheduleService
from app.source.mock import schedule as mock_schedule
from app.source.mock.schedule import GROUP_101_ID, MockScheduleSource
from scripts.export_openapi import verify_openapi_contract

pytestmark = pytest.mark.contract
PARAMS = {"group_id": GROUP_101_ID, "date_from": "2026-11-30", "date_to": "2026-12-07"}
HEADERS = {"Authorization": "Bearer local-test"}
URL = "/api/v1/schedule"
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
def schedule_source(monkeypatch):
    """Подключить источник T3 и проверяемый кэш без внешних сервисов."""
    monkeypatch.setattr(settings, "app_env", "dev")
    source = Mock(spec=MockScheduleSource)
    source.fetch = AsyncMock(wraps=MockScheduleSource().fetch)
    cache = AsyncMock(spec=ScheduleCache)
    cache.get_revision.return_value = "0"
    saved: dict[str, ScheduleList] = {}
    cache.get.side_effect = lambda key, revision: saved.get(key)
    cache.set.side_effect = lambda key, value, ttl, revision: saved.__setitem__(key, value)
    snapshots = AsyncMock(spec=ScheduleSnapshotStore)
    reserved: dict[str, ScheduleList] = {}
    snapshots.save.side_effect = lambda key, value: reserved.__setitem__(key, value)
    snapshots.load.side_effect = lambda key: reserved.get(key)
    status = AsyncMock()
    status.load.return_value = {}
    monkeypatch.setattr(app.state, "schedule_source_status", status, raising=False)
    monkeypatch.setattr(app.state, "schedule_status_repository", None, raising=False)
    monkeypatch.setattr(app.state, "schedule_snapshots", snapshots, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", ScheduleCircuitBreaker(), raising=False)
    service = ScheduleService(source, cache)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    return source, saved


def validate_body(payload, status=200):
    """Сверить реальный ответ с независимой эталонной YAML-схемой."""
    spec = yaml.safe_load((BACKEND / "openapi/openapi.yaml").read_text(encoding="utf-8"))
    response = spec["paths"][URL]["get"]["responses"][str(status)]
    media = "application/json" if status == 200 else "application/problem+json"
    schema = response["content"][media]["schema"] | {"components": spec["components"]}
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


@pytest.mark.parametrize("view", ["flat", "by_day"])
async def test_views_cache_and_etag(client: AsyncClient, schedule_source, view):
    """Проверить форму страницы, кэш и 304 для обоих представлений."""
    source, _ = schedule_source
    params = PARAMS | {"view": view}
    first = await client.get(URL, params=params, headers=HEADERS)
    assert first.status_code == 200
    validate_body(first.json())
    if view == "flat":
        assert [item["id"] for item in first.json()["items"]] == ["mock-001", "mock-003", "mock-006"]
    else:
        assert [day["date"] for day in first.json()["items"]] == ["2026-11-30", "2026-12-01", "2026-12-07"]
        assert all(day["items"] for day in first.json()["items"])
    repeat = await client.get(URL, params=params, headers=HEADERS | {"If-None-Match": first.headers["ETag"]})
    assert repeat.status_code == 304
    assert repeat.content == b""
    source.fetch.assert_awaited_once()


async def test_etag_does_not_cross_views(client: AsyncClient, schedule_source):
    """Выдать новое представление целиком при смене flat на by_day."""
    first = await client.get(URL, params=PARAMS, headers=HEADERS)
    grouped = await client.get(
        URL, params=PARAMS | {"view": "by_day"}, headers=HEADERS | {"If-None-Match": first.headers["ETag"]}
    )
    assert grouped.status_code == 200
    assert grouped.headers["ETag"] != first.headers["ETag"]
    assert schedule_source[0].fetch.await_count == 2


@pytest.mark.parametrize("view", ["flat", "by_day"])
@pytest.mark.parametrize("sort", ["date,pair_number", "-date,-pair_number"])
async def test_pages_preserve_filters_and_order(client: AsyncClient, schedule_source, view, sort):
    """Пройти все страницы без потери и повторения занятий."""
    params = PARAMS | {"view": view, "sort": sort, "limit": 1}
    ids = []
    for _ in range(4):
        response = await client.get(URL, params=params, headers=HEADERS)
        assert response.status_code == 200
        payload = response.json()
        validate_body(payload)
        items = (
            payload["items"]
            if view == "flat"
            else [item for day in payload["items"] for item in day["items"]]
        )
        assert len(items) == 1
        ids.extend(item["id"] for item in items)
        cursor = payload["meta"]["next_cursor"]
        if cursor is None:
            break
        params["cursor"] = cursor
    expected = ["mock-001", "mock-003", "mock-006"]
    assert ids == (list(reversed(expected)) if sort.startswith("-") else expected)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"date_to": "2027-03-02"}, "period_too_long"),
        ({"group_id": None}, "missing_filter"),
        ({"date_from": "2026-12-08"}, "validation_error"),
        ({"lesson_type": "invalid"}, "validation_error"),
        ({"limit": 0}, "validation_error"),
        ({"limit": 201}, "validation_error"),
        ({"sort": "date,id"}, "validation_error"),
        ({"sort": "date,-date"}, "validation_error"),
        ({"sort": "pair_number;DROP TABLE"}, "validation_error"),
        ({"view": "invalid"}, "validation_error"),
        ({"cursor": "invalid"}, "validation_error"),
        ({"group_id": "invalid"}, "validation_error"),
        ({"date_from": "not-a-date"}, "validation_error"),
    ],
)
async def test_validation_contract(client: AsyncClient, schedule_source, changes, code):
    """Вернуть предусмотренный ТЗ код ошибки с trace_id."""
    params = {key: value for key, value in (PARAMS | changes).items() if value is not None}
    response = await client.get(URL, params=params, headers=HEADERS)
    assert response.status_code == 400
    assert response.json()["code"] == code
    assert response.json()["trace_id"]
    validate_body(response.json(), 400)


@pytest.mark.parametrize("view", ["flat", "by_day"])
async def test_empty_and_cancelled(client: AsyncClient, schedule_source, view):
    """Вернуть пустую коллекцию и поддержать отмены в источнике с такими данными."""
    empty = await client.get(URL, params=PARAMS | {"view": view, "lesson_type": "exam"}, headers=HEADERS)
    assert empty.status_code == 200
    assert empty.json()["items"] == []
    validate_body(empty.json())
    cancelled = await client.get(
        URL, params=PARAMS | {"include_cancelled": "true", "lesson_type": "lab"}, headers=HEADERS
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["items"][0]["is_cancelled"] is True


async def test_exact_period_limit_is_allowed(client: AsyncClient, schedule_source):
    """Принять включительный период ровно 92 дня."""
    response = await client.get(URL, params=PARAMS | {"date_to": "2027-03-01"}, headers=HEADERS)
    assert response.status_code == 200
    validate_body(response.json())


async def test_by_day_can_continue_same_day(client: AsyncClient, schedule_source, monkeypatch):
    """Пройти границу страниц внутри одного дня без пропуска занятий."""
    entries = [
        entry.model_copy(update={"date": date(2026, 11, 30), "pair_number": pair})
        for entry, pair in zip(
            [
                item
                for item in mock_schedule._ENTRIES
                if item.group.id == GROUP_101_ID and not item.is_cancelled
            ],
            (3, 1, 2),
            strict=True,
        )
    ]
    monkeypatch.setattr(mock_schedule, "_ENTRIES", tuple(entries))
    params = PARAMS | {"view": "by_day", "limit": 1}
    pairs = []
    for _ in range(3):
        response = await client.get(URL, params=params, headers=HEADERS)
        assert response.status_code == 200
        payload = response.json()
        validate_body(payload)
        assert len(payload["items"]) == 1
        assert payload["items"][0]["date"] == "2026-11-30"
        pairs.extend(item["pair_number"] for item in payload["items"][0]["items"])
        params["cursor"] = payload["meta"]["next_cursor"]
    assert pairs == [1, 2, 3]
    assert params["cursor"] is None


async def test_authentication_precedes_cache(client: AsyncClient, schedule_source):
    """Вернуть 401 до чтения источника для условного запроса без токена."""
    response = await client.get(URL, params=PARAMS, headers={"If-None-Match": "*"})
    assert response.status_code == 401
    schedule_source[0].fetch.assert_not_awaited()
    validate_body(response.json(), 401)


async def test_unknown_parameter_is_logged(client: AsyncClient, schedule_source, monkeypatch):
    """Игнорировать неизвестный параметр и записать предупреждение без его значения."""
    from app.api.v1.schedule import logger

    warning = Mock()
    monkeypatch.setattr(logger, "warning", warning)
    response = await client.get(URL, params=PARAMS | {"unknown": "private-value"}, headers=HEADERS)
    assert response.status_code == 200
    warning.assert_called_once_with("schedule_unknown_parameters", count=1)


async def test_by_day_fallback(client: AsyncClient, schedule_source):
    """Сохранить представление и признак stale при отказе источника."""
    source, cache = schedule_source
    params = PARAMS | {"view": "by_day"}
    first = await client.get(URL, params=params, headers=HEADERS)
    cache.clear()
    source.fetch.side_effect = ConnectionError("test outage")
    fallback = await client.get(URL, params=params, headers=HEADERS)
    assert fallback.status_code == 200
    assert fallback.json() == first.json()
    assert fallback.headers["X-Data-Stale"] == "true"
    validate_body(fallback.json())


def test_openapi_operation_matches_both_files():
    """Проверить параметры, схемы и ответы расписания в обеих копиях контракта."""
    actual = app.openapi()
    for path in (
        BACKEND / "openapi/openapi.yaml",
        BACKEND.parent / "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    ):
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
        expected = spec["paths"][URL]["get"]
        generated = actual["paths"][URL]["get"]
        assert expected["operationId"] == generated["operationId"] == "getSchedule"
        normalized = []
        for param in generated["parameters"]:
            item = {key: value for key, value in param.items() if key != "description"}
            if item["name"] in {"group_id", "teacher_id", "room_id", "student_id"}:
                item["schema"] = next(part for part in item["schema"]["anyOf"] if part.get("type") != "null")
            normalized.append(item)
        assert [
            {key: value for key, value in param.items() if key != "description"}
            for param in expected["parameters"]
        ] == normalized
        assert expected["responses"] == generated["responses"]
        for name in (
            "ScheduleEntry",
            "ScheduleList",
            "ScheduleByDay",
            "ScheduleDay",
            "SourceInfo",
            "PageMeta",
            "Ref",
        ):
            assert spec["components"]["schemas"][name] == actual["components"]["schemas"][name]


@pytest.mark.parametrize("change", ["sort", "response", "schema"])
def test_contract_gate_rejects_schedule_regressions(change):
    """Отклонить регресс параметров, ответов или вложенной схемы расписания."""
    actual = deepcopy(app.openapi())
    operation = actual["paths"][URL]["get"]
    if change == "sort":
        next(p for p in operation["parameters"] if p["name"] == "sort")["schema"]["default"] = "date"
    elif change == "response":
        operation["responses"].pop("501")
    else:
        actual["components"]["schemas"]["ScheduleEntry"]["properties"]["pair_number"]["maximum"] = 11
    with pytest.raises(ValueError):
        verify_openapi_contract(actual)
