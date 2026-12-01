"""Выдача и ограничение области журнала в T7.1."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.main import app
from app.models.base import Base
from app.models.journal import Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher

URL = "/api/v1/journal/offerings"
pytestmark = pytest.mark.contract


async def test_offerings_require_authentication(client, offerings, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "dev")
    response = await client.get(URL)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


@pytest.fixture
def offerings(monkeypatch):
    engine = create_engine("sqlite://").execution_options(schema_translate_map={"education": None})
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        first = Offering(curriculum_unit_id=uuid4(), teacher_id=uuid4(), group_id="101", period_id=uuid4())
        second = Offering(curriculum_unit_id=uuid4(), teacher_id=uuid4(), group_id="202", period_id=uuid4())
        session.add_all(
            [
                ScheduleGroup(source_id="101", short_title="ИТ-101"),
                ScheduleGroup(source_id="202"),
                ScheduleDiscipline(
                    source_id="1", title="Математика", source_guid=str(first.curriculum_unit_id)
                ),
                ScheduleTeacher(
                    source_id="2", role_guid=str(first.teacher_id), first_name="Анна", last_name="Иванова"
                ),
                first,
                second,
            ]
        )
        session.commit()
        db = AsyncMock(spec=AsyncSession)
        db.execute.side_effect = session.execute
        monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
        yield first, second
    engine.dispose()


async def test_filters_and_dictionary_refs(client, offerings, monkeypatch):
    first, second = offerings
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("u", "u", ("methodist",)))
    response = await client.get(
        URL,
        params={
            "group_id": first.group_id,
            "teacher_id": str(first.teacher_id),
            "period_id": str(first.period_id),
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "id": str(first.id),
                "discipline": {"id": "1", "name": "Математика"},
                "group": {"id": "101", "name": "ИТ-101"},
                "teacher": {"id": str(first.teacher_id), "name": "Иванова Анна"},
                "period": {"id": str(first.period_id), "name": str(first.period_id)},
            }
        ],
        "meta": {"next_cursor": None, "total": 1, "limit": 50},
    }
    fallback = (await client.get(URL, params={"group_id": "202"})).json()["items"][0]
    assert fallback["group"] == {"id": "202", "name": "202"}
    assert fallback["discipline"]["name"] == str(second.curriculum_unit_id)
    invalid = await client.get(URL, params={"group_id": "000"})
    assert invalid.status_code == 400
    assert invalid.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize(
    ("role", "groups", "children", "child_groups", "expected"),
    [
        ("teacher", ("202",), (), (), 1),
        ("teacher", (), (), (), 1),
        ("student", ("101",), (), (), 1),
        ("curator", ("101",), (), (), 1),
        ("parent", ("101",), (), ("101",), 0),
        ("parent", (), ("child",), ("101",), 1),
        ("parent", ("101",), ("child",), (), 0),
        ("admin", (), (), (), 2),
    ],
)
async def test_read_scope(client, offerings, monkeypatch, role, groups, children, child_groups, expected):
    first, second = offerings
    user = User(
        str(first.teacher_id),
        "u",
        (role,),
        groups,
        schedule_child_ids=children,
        journal_child_group_ids=child_groups,
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    response = await client.get(URL)
    assert response.status_code == 200
    assert response.json()["meta"]["total"] == expected
    if expected == 1:
        assert response.json()["items"][0]["id"] == str(first.id)
        narrowed = await client.get(URL, params={"teacher_id": str(second.teacher_id)})
        assert narrowed.json()["items"] == []
