"""Контракт и права чтения дисциплин журнала T7.1."""

import errno
import socket
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, object_session

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.lks_db import create_lks_engine, get_lks_session
from app.main import app
from app.models.base import Base
from app.models.grading_scale import GradingScale
from app.models.journal import Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher

URL = "/api/v1/journal/offerings"
CONTRACT = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_text(encoding="utf-8")
)
pytestmark = [pytest.mark.contract, pytest.mark.usefixtures("trusted_resource_access")]


@pytest.fixture
def journal(monkeypatch):
    engine = create_engine("sqlite://").execution_options(
        schema_translate_map={"education": None, "app": None}
    )
    try:
        Base.metadata.create_all(engine)
        with Session(engine, expire_on_commit=False) as session:
            offerings = [
                Offering(curriculum_unit_id=uuid4(), teacher_id=uuid4(), period_id=uuid4(), group_id=group)
                for group in ("101", "101", "202")
            ]
            scale = GradingScale(id=uuid4(), name="Пятибалльная", values=["2", "3", "4", "5"])
            first, _, third = offerings
            third.grading_scale_id = scale.id
            discipline_guid = str(first.curriculum_unit_id)
            session.add_all(
                [
                    ScheduleGroup(source_id="101", short_title="ИТ-101"),
                    ScheduleGroup(source_id="202"),
                    ScheduleDiscipline(source_id="11", title="Математика", source_guid=discipline_guid),
                    ScheduleDiscipline(source_id="21", title="Дубликат", source_guid=discipline_guid.upper()),
                    ScheduleTeacher(
                        source_id="12", role_guid=str(first.teacher_id).upper(), last_name="Иванова"
                    ),
                    scale,
                    *offerings,
                ]
            )
            session.commit()
            db = AsyncMock(spec=AsyncSession)
            db.execute.side_effect = session.execute
            monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
            yield offerings
    finally:
        engine.dispose()


async def test_offerings_require_authentication(client, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "dev")
    response = await client.get(URL)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


@pytest.mark.parametrize(
    ("role", "children", "child_groups", "expected"),
    [
        ("teacher", (), (), (0,)),
        ("student", (), (), (0, 1)),
        ("curator", (), (), (0, 1)),
        ("parent", ("child",), ("202",), (2,)),
        ("parent", ("child",), (), ()),
        ("parent", (), ("202",), ()),
        ("methodist", (), (), (0, 1, 2)),
        ("admin", (), (), (0, 1, 2)),
        ("guest", (), (), None),
    ],
)
async def test_offerings_match_user_scope(
    client, journal, monkeypatch, role, children, child_groups, expected
):
    user = User(
        str(journal[0].teacher_id),
        "u",
        (role,),
        schedule_group_ids=("101",),
        schedule_child_ids=children,
        journal_child_group_ids=child_groups,
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    response = await client.get(URL)
    if expected is None:
        assert response.status_code == 403
        assert response.json()["code"] == "insufficient_scope"
        return
    assert response.status_code == 200
    data = response.json()
    assert [item["id"] for item in data["items"]] == sorted(str(journal[index].id) for index in expected)
    assert data["meta"] == {"next_cursor": None, "total": len(expected), "limit": 50}


async def test_filters_and_response_contract(client, journal, monkeypatch):
    first, second, third = journal
    user = User(str(first.teacher_id), "teacher", ("teacher",), schedule_teacher_id=str(second.teacher_id))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)

    response = await client.get(
        URL,
        params={
            "group_id": first.group_id,
            "teacher_id": str(first.teacher_id),
            "period_id": str(first.period_id),
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["items"] == [
        {
            "id": str(first.id),
            "discipline": {"id": "11", "name": "Математика"},
            "group": {"id": "101", "name": "ИТ-101"},
            "teacher": {"id": str(first.teacher_id), "name": "Иванова"},
            "period": {"id": str(first.period_id), "name": str(first.period_id)},
        }
    ]

    operation = CONTRACT["paths"][URL]["get"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    Draft202012Validator(
        schema | {"components": CONTRACT["components"]}, format_checker=FormatChecker()
    ).validate(data)
    assert app.openapi()["paths"][URL]["get"]["operationId"] == operation["operationId"]

    for params in ({"teacher_id": str(second.teacher_id)}, {"period_id": str(second.period_id)}):
        empty = await client.get(URL, params=params)
        assert empty.status_code == 200
        assert empty.json()["items"] == []

    for params in (
        {"group_id": "0"},
        {"teacher_id": "bad"},
        {"period_id": "bad"},
        {"limit": 201},
        {"limit": 0},
        {"cursor": "bad"},
    ):
        invalid = await client.get(URL, params=params)
        assert invalid.status_code == 400
        assert invalid.headers["content-type"] == "application/problem+json"

    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", ("admin",)))
    fallback = (await client.get(URL, params={"group_id": "202"})).json()["items"][0]
    assert fallback["group"] == {"id": "202", "name": "202"}
    assert fallback["discipline"]["name"] == str(third.curriculum_unit_id)
    assert fallback["teacher"]["name"] == str(third.teacher_id)
    assert fallback["grading_scale_id"] == str(third.grading_scale_id)


@pytest.mark.parametrize(("count", "limit"), [(50, 50), (51, 50), (201, 200)])
async def test_offerings_pages_cover_filtered_scope(client, journal, monkeypatch, count, limit):
    first = journal[0]
    session = object_session(first)
    page_members = [first]
    for _ in range(count - 1):
        page_members.append(
            Offering(
                curriculum_unit_id=uuid4(),
                teacher_id=first.teacher_id,
                period_id=first.period_id,
                group_id=first.group_id,
            )
        )
    session.add_all(page_members)
    session.commit()
    user = User(str(first.teacher_id), "owner", ("teacher",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    params = {"period_id": str(first.period_id)}
    if limit != 50:
        params["limit"] = limit
    found = []
    for start in range(0, count, limit):
        page = (await client.get(URL, params=params)).json()
        ids = [item["id"] for item in page["items"]]
        assert len(ids) == min(limit, count - start)
        cursor = ids[-1] if start + limit < count else None
        assert page["meta"] == {"total": count, "limit": limit, "next_cursor": cursor}
        found.extend(ids)
        params["cursor"] = cursor
    assert found == sorted(str(item.id) for item in page_members)


@pytest.mark.integration
async def test_offerings_connection_refusal_returns_problem(client, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", ("admin",)))
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        engine = create_async_engine(f"postgresql+asyncpg://127.0.0.1:{port}/test")
        try:
            monkeypatch.setattr(app.state, "db_sessions", async_sessionmaker(engine), raising=False)
            response = await client.get(URL)
            assert response.status_code == 503
            assert response.headers["content-type"] == "application/problem+json"
            assert response.json()["code"] == "schedule_source_unavailable"
        finally:
            await engine.dispose()


async def test_offerings_database_dns_failure_returns_problem(client, monkeypatch):
    host = "journal-db.invalid"
    resolve = socket.getaddrinfo

    def lookup(name, *args, **kwargs):
        if name == host:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return resolve(name, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", ("admin",)))
    engine = create_lks_engine(f"postgresql+asyncpg://{host}/test")
    try:
        monkeypatch.setattr(app.state, "db_sessions", async_sessionmaker(engine), raising=False)
        response = await client.get(URL)
        assert response.status_code == 503
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == "schedule_source_unavailable"
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (OSError(errno.ENETUNREACH, "network unreachable"), 503, "schedule_source_unavailable"),
        (OSError(errno.EHOSTUNREACH, "host unreachable"), 503, "schedule_source_unavailable"),
        (OSError(errno.ECONNREFUSED, "connection refused"), 503, "schedule_source_unavailable"),
        (
            OSError("Multiple exceptions: host unreachable, connection refused"),
            503,
            "schedule_source_unavailable",
        ),
        (ExceptionGroup("addresses", [OSError("IPv4"), OSError("IPv6")]), 503, "schedule_source_unavailable"),
        (ExceptionGroup("mixed", [OSError("IPv4"), ValueError("invalid option")]), 500, "internal_error"),
        (ValueError("invalid option"), 500, "internal_error"),
    ],
)
async def test_offerings_database_connect_errors(client, monkeypatch, error, status, code):
    connect = AsyncMock(side_effect=error)
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", ("admin",)))
    engine = create_lks_engine("postgresql+asyncpg://journal-db.invalid/test")
    try:
        monkeypatch.setattr(app.state, "db_sessions", async_sessionmaker(engine), raising=False)
        response = await client.get(URL)
        connect.assert_awaited_once()
        assert response.status_code == status
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == code
    finally:
        await engine.dispose()
