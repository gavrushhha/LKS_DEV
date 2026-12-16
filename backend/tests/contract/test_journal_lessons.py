"""Проверки SQL-выборки и API занятий журнала T7.2."""

from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.main import app
from app.models.base import Base
from app.models.journal import Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository, OfferingReadScope
from scripts.export_openapi import _verify_parameters, verify_openapi_contract

OFFERING_ID = UUID(int=1)
OTHER_OFFERING_ID = UUID(int=2)
EMPTY_OFFERING_ID = UUID(int=3)
PERIOD_ID = UUID(int=4)
FIRST_DAY = date(2026, 9, 1)
SECOND_DAY = date(2026, 9, 2)
THIRD_DAY = date(2026, 9, 3)
ROUTE = "/api/v1/journal/offerings/{offering_id}/lessons"
URL = ROUTE.format(offering_id=OFFERING_ID)
HEADERS = {"Authorization": "Bearer dev"}
SCOPE = OfferingReadScope(unrestricted=True)
CONTRACT = yaml.safe_load((Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_bytes())
pytestmark = [pytest.mark.contract, pytest.mark.usefixtures("trusted_resource_access")]


@pytest.fixture
def session():
    engine = create_engine("sqlite://").execution_options(
        schema_translate_map={"education": None, "app": None}
    )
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
def journal_db(session: Session):
    db = AsyncMock(spec=AsyncSession)
    db.execute.side_effect = session.execute
    return db


@pytest.fixture
def repository(journal_db) -> JournalRepository:
    return JournalRepository(journal_db)


@pytest.fixture
def journal_api(journal_db, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: journal_db)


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
    result = await repository.list_lessons(OFFERING_ID, SCOPE, date_from=date_from, date_to=date_to)
    assert result is not None and result.allowed
    assert [lesson.id for lesson in result.lessons] == [UUID(int=lesson_id) for lesson_id in ids]


@pytest.mark.parametrize(
    ("status", "expected"),
    [(None, False), ("draft", True), ("formed", True), ("closed", True), ("signed", True)],
)
async def test_list_lessons_preserves_any_closed_statement_in_period(repository, session, status, expected):
    versions = [(OFFERING_ID, uuid4(), 99, "closed"), (OTHER_OFFERING_ID, PERIOD_ID, 99, "closed")]
    if status is not None:
        versions.extend([(OFFERING_ID, PERIOD_ID, 1, "closed"), (OFFERING_ID, PERIOD_ID, 2, status)])
    session.add_all(
        Statement(offering_id=offering, period_id=period, version=version, status=state, rows=[])
        for offering, period, version, state in versions
    )
    session.commit()

    result = await repository.list_lessons(OFFERING_ID, SCOPE)
    assert result is not None and result.closed is expected


@pytest.mark.parametrize(
    ("role", "claims", "status"),
    [
        ("methodist", {}, 200),
        ("admin", {}, 200),
        ("teacher", {}, 200),
        ("teacher", {"id": str(UUID(int=100))}, 403),
        ("student", {"schedule_group_ids": ("101",)}, 200),
        ("student", {"schedule_group_ids": ("202",)}, 403),
        ("curator", {"schedule_group_ids": ("101",)}, 200),
        ("parent", {"schedule_child_ids": ("child",), "journal_child_group_ids": ("101",)}, 200),
        ("parent", {"schedule_child_ids": ("child",), "schedule_group_ids": ("101",)}, 403),
        ("parent", {"journal_child_group_ids": ("101",)}, 403),
        ("guest", {}, 403),
    ],
)
async def test_lesson_access(client, journal_api, session, monkeypatch, role, claims, status):
    owner = session.get(Offering, OFFERING_ID)
    user = User(**({"id": str(owner.teacher_id), "login": "u", "roles": (role,)} | claims))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    response = await client.get(URL)
    if status == 403:
        assert_problem(response, 403, "insufficient_scope")
    else:
        assert response.status_code == 200 and len(response.json()) == 5


def assert_problem(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == code
    assert response.json()["trace_id"]


async def test_lesson_empty_missing_and_invalid_requests(client, journal_api):
    assert_problem(await client.get(URL), 401, "unauthorized")
    missing = await client.get(ROUTE.format(offering_id=uuid4()), headers=HEADERS)
    assert_problem(missing, 404, "not_found")
    empty = await client.get(ROUTE.format(offering_id=EMPTY_OFFERING_ID), headers=HEADERS)
    assert empty.status_code == 200 and empty.json() == []
    for path, params in (
        (ROUTE.format(offering_id="invalid"), {}),
        (URL, {"date_from": "2026-09-02", "date_to": "2026-09-01"}),
        (URL, {"date_to": "2026-09-01T00:00:00"}),
    ):
        assert_problem(await client.get(path, headers=HEADERS, params=params), 400, "validation_error")


async def test_lesson_response_contract_and_etag(client, journal_api, session):
    full = await client.get(URL, headers=HEADERS)
    assert full.status_code == 200
    items = full.json()
    assert [item["id"] for item in items] == [str(UUID(int=key)) for key in (1, 4, 2, 3, 5)]
    scoped = {"date_from": "2026-09-02", "date_to": "2026-09-02"}
    same = await client.get(URL, headers=HEADERS, params=scoped)
    assert same.status_code == 200 and same.json() == items[1:4]
    assert len({item["etag"] for item in items}) == 5
    assert all(item["etag"].startswith('"') and item["etag"].endswith('"') for item in items)

    lesson = session.get(Lesson, UUID(int=4))
    lesson.homework = "Новая задача"
    session.commit()
    updated = (await client.get(URL, headers=HEADERS, params=scoped)).json()
    assert updated[0]["homework"] == "Новая задача" and updated[0]["etag"] != items[1]["etag"]
    assert updated[1:] == items[2:4]
    session.add(Statement(offering_id=OFFERING_ID, period_id=PERIOD_ID, version=1, status="closed", rows=[]))
    session.commit()
    closed = (await client.get(URL, headers=HEADERS, params=scoped)).json()
    assert all(new["closed"] and new["etag"] != old["etag"] for new, old in zip(closed, updated, strict=True))

    operation = app.openapi()["paths"][ROUTE]["get"]
    assert operation["operationId"] == CONTRACT["paths"][ROUTE]["get"]["operationId"]
    assert {"bearerAuth": []} in operation["security"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]["type"] == "array"
    for code in ("400", "403", "404"):
        assert set(operation["responses"][code]["content"]) == {"application/problem+json"}

    fields = CONTRACT["components"]["schemas"]["Lesson"]["properties"]
    properties = {
        name: field | {"type": [field["type"], "null"]} if field.get("nullable") else field
        for name, field in fields.items()
    }
    schema = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        "required": list(fields),
    }
    Draft202012Validator({"type": "array", "items": schema}, format_checker=FormatChecker()).validate(closed)


def test_lesson_create_openapi_contract():
    schema = app.openapi()
    operation = schema["paths"][ROUTE]["post"]
    expected = CONTRACT["paths"][ROUTE]["post"]
    assert operation["operationId"] == expected["operationId"]
    assert operation["security"] == [{"bearerAuth": []}]
    assert operation["requestBody"] == expected["requestBody"]
    body = schema["components"]["schemas"]["LessonCreate"]
    assert body["required"] == CONTRACT["components"]["schemas"]["LessonCreate"]["required"]
    assert set(operation["responses"]["201"]["content"]) == {"application/json"}
    problem = {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}
    for status in ("400", "401", "403", "404", "409", "422", "503"):
        assert operation["responses"][status]["content"] == problem


def test_lesson_patch_openapi_contract():
    route = "/api/v1/journal/lessons/{lesson_id}"
    expected = CONTRACT["paths"][route]
    schema = app.openapi()
    patch = schema["paths"][route]["patch"]
    assert patch["operationId"] == expected["patch"]["operationId"]
    assert patch["security"] == [{"bearerAuth": []}]
    _verify_parameters(
        "OpenAPI",
        route,
        patch["parameters"],
        [expected["parameters"][0], CONTRACT["components"]["parameters"]["IfMatch"]],
    )
    assert next(param for param in patch["parameters"] if param["in"] == "path")["schema"]["format"] == "uuid"
    body = patch["requestBody"]
    assert body["required"] is True
    schemas = schema["components"]["schemas"]
    actual_body = schemas[body["content"]["application/json"]["schema"]["$ref"].split("/")[-1]]
    assert actual_body["type"] == "object" and not actual_body.get("required")
    expected_body = expected["patch"]["requestBody"]["content"]["application/json"]["schema"]
    assert {
        name: {k: v for k, v in prop.items() if k != "title"}
        for name, prop in actual_body["properties"].items()
    } == expected_body["properties"]

    responses = patch["responses"]
    assert set(responses) == set(expected["patch"]["responses"]) | {"400", "401", "404", "422", "503"}
    assert all("ETag" in responses[code]["headers"] for code in ("200", "412"))
    problem = {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}
    assert all(response["content"] == problem for code, response in responses.items() if code != "200")
    lesson = responses["200"]["content"]["application/json"]["schema"]
    list_lesson = schema["paths"][ROUTE]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert lesson == list_lesson["items"]
    assert set(schemas[lesson["$ref"].split("/")[-1]]["properties"]) == set(
        CONTRACT["components"]["schemas"]["Lesson"]["properties"]
    )


@pytest.mark.parametrize(
    ("route", "method"),
    [
        ("/api/v1/journal/offerings", "get"),
        (ROUTE, "get"),
        (ROUTE, "post"),
        ("/api/v1/journal/lessons/{lesson_id}", "patch"),
    ],
)
def test_export_rejects_missing_journal_operation(route, method):
    schema = deepcopy(app.openapi())
    del schema["paths"][route][method]
    with pytest.raises(ValueError, match=method.upper()):
        verify_openapi_contract(schema)


def test_export_rejects_changed_lesson_create_limit():
    schema = deepcopy(app.openapi())
    schema["components"]["schemas"]["LessonCreate"]["properties"]["pair_number"]["maximum"] = 11
    with pytest.raises(ValueError, match="POST"):
        verify_openapi_contract(schema)
