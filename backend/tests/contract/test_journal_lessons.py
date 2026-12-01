"""HTTP-сценарии занятий журнала."""

from datetime import date
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.main import app
from app.models.base import Base
from app.models.journal import Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleGroup

pytestmark = pytest.mark.contract


@pytest.fixture
def journal(monkeypatch):
    engine = create_engine("sqlite://").execution_options(schema_translate_map={"education": None})
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        offering = Offering(curriculum_unit_id=uuid4(), teacher_id=uuid4(), group_id="101", period_id=uuid4())
        session.add_all([ScheduleGroup(source_id="101", title="ИТ-101"), offering])
        session.flush()
        lessons = [
            Lesson(offering_id=offering.id, date=day, pair_number=pair, lesson_type="practice")
            for day, pair in [(date(2026, 12, 2), 1), (date(2026, 12, 1), 3), (date(2026, 12, 1), 1)]
        ]
        session.add_all(lessons)
        session.commit()
        db = AsyncMock(spec=AsyncSession)
        db.get.side_effect = session.get
        db.scalar.side_effect = session.scalar
        db.scalars.side_effect = session.scalars
        monkeypatch.setitem(app.dependency_overrides, get_lks_session, lambda: db)
        monkeypatch.setitem(
            app.dependency_overrides,
            get_current_user,
            lambda: User(str(offering.teacher_id), "teacher", ("teacher",)),
        )
        yield session, offering, lessons
    engine.dispose()


async def test_lessons_date_filters_order_and_closure(client, journal):
    session, offering, lessons = journal
    url = f"/api/v1/journal/offerings/{offering.id}/lessons"
    response = await client.get(url)
    assert response.status_code == 200
    items = response.json()
    assert [item["id"] for item in items] == [str(lessons[index].id) for index in (2, 1, 0)]
    assert all(not item["closed"] and item["etag"].startswith('"') for item in items)
    same_day = await client.get(url, params={"date_from": "2026-12-01", "date_to": "2026-12-01"})
    assert same_day.json() == items[:2]
    later = await client.get(url, params={"date_from": "2026-12-03"})
    assert later.status_code == 200
    assert later.json() == []
    session.add(
        Statement(offering_id=offering.id, period_id=offering.period_id, version=1, status="signed", rows=[])
    )
    session.commit()
    closed = await client.get(url, params={"date_to": "2026-12-01"})
    assert all(item["closed"] for item in closed.json())
    assert closed.json()[0]["etag"] != items[0]["etag"]


async def test_lessons_scope_and_bad_dates(client, journal, monkeypatch):
    _, offering, _ = journal
    url = f"/api/v1/journal/offerings/{offering.id}/lessons"
    response = await client.get(url, params={"date_from": "2026-12-03", "date_to": "2026-12-01"})
    assert response.status_code == 400
    assert response.json()["code"] == "validation_error"
    missing = await client.get(f"/api/v1/journal/offerings/{uuid4()}/lessons")
    assert missing.status_code == 404
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "t", ("teacher",))
    )
    forbidden = await client.get(url)
    assert forbidden.status_code == 403
    assert forbidden.headers["content-type"] == "application/problem+json"
