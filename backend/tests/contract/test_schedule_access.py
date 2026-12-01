"""Изоляция Т4.5."""

from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.schedule_access import authorize_schedule
from app.core.schedule_deps import get_schedule_service
from app.main import app
from app.schemas.schedule import ScheduleEntry, ScheduleList
from app.services.schedule_fallback import ScheduleReadResult
from app.services.schedule_service import ScheduleService

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    "role,group,teacher,child,ok",
    [
        ("student", "101", None, None, True),
        ("student", "999", None, None, False),
        ("student", "101", None, "999", False),
        ("teacher", None, "201", "999", False),
        ("teacher", None, "201", None, True),
        ("teacher", None, "999", None, False),
        ("parent", None, None, "301", True),
        ("parent", None, None, "999", False),
        ("curator", "101", None, None, True),
        ("admin", "999", None, None, True),
    ],
)
def test_scope(role, group, teacher, child, ok):
    u = User("u", "u", (role,), ("101",), "201", ("301",))
    if ok:
        authorize_schedule(u, group, teacher, child)
    else:
        with pytest.raises(ApiError):
            authorize_schedule(u, group, teacher, child)


@pytest.mark.parametrize("role", ["student", "teacher", "parent"])
async def test_card(client, monkeypatch, role):
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    u = User("u", "u", (role,), ("101",), "201", ("301",))
    service = AsyncMock(spec=ScheduleService)
    service.access_scope = "test"
    own = ScheduleEntry(
        id="own",
        date="2026-11-30",
        pair_number=1,
        group={"id": "101", "name": "Own"},
        teacher={"id": "201", "name": "Own"},
    )
    foreign = ScheduleEntry(
        id="foreign",
        date="2026-11-30",
        pair_number=1,
        group={"id": "999", "name": "Secret"},
        teacher={"id": "999", "name": "Secret"},
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: u)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    monkeypatch.setattr(app.state, "schedule_snapshots", None, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", None, raising=False)
    for entry, status in [(own, 200), (foreign, 404)]:
        service.read_entry.return_value = ScheduleReadResult(
            schedule=ScheduleList(items=[] if role == "parent" and status == 404 else [entry]), is_stale=False
        )
        r = await client.get("/api/v1/schedule/entries/" + entry.id)
        assert r.status_code == status
        if status == 404:
            assert r.json()["code"] == "not_found"
            assert r.headers["Cache-Control"] == "no-store"
            assert "Secret" not in r.text
    service.read_schedule.assert_not_called()


async def test_combined_parent_teacher_enforces_post_check(client, monkeypatch):
    """Для роли parent+teacher запись не из личного снимка ребёнка проверяется через can_read_entry."""
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    user = User("u", "u", ("parent", "teacher"), (), "201", ("301",))
    service = AsyncMock(spec=ScheduleService)
    service.access_scope = "test"
    foreign = ScheduleEntry(
        id="foreign",
        date="2026-11-30",
        pair_number=1,
        group={"id": "999", "name": "Secret"},
        teacher={"id": "999", "name": "Secret"},
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    monkeypatch.setattr(app.state, "schedule_snapshots", None, raising=False)
    monkeypatch.setattr(app.state, "schedule_breaker", None, raising=False)

    service.read_entry.return_value = ScheduleReadResult(
        schedule=ScheduleList(items=[foreign]), is_stale=False, from_parent_scope=False
    )
    denied = await client.get("/api/v1/schedule/entries/foreign")
    assert denied.status_code == 404
    assert "Secret" not in denied.text

    service.read_entry.return_value = ScheduleReadResult(
        schedule=ScheduleList(items=[foreign]), is_stale=False, from_parent_scope=True
    )
    allowed = await client.get("/api/v1/schedule/entries/foreign")
    assert allowed.status_code == 200


@pytest.mark.parametrize(
    "role,query", [("student", "group_id=999"), ("teacher", "teacher_id=999"), ("parent", "student_id=999")]
)
async def test_foreign_filter_never_reads_source(client, monkeypatch, role, query):
    service = AsyncMock(spec=ScheduleService)
    user = User("u", "u", (role,), ("101",), "201", ("301",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_schedule_service, lambda: service)
    r = await client.get(
        "/api/v1/schedule?date_from=2026-11-30&date_to=2026-11-30&" + query, headers={"If-None-Match": "*"}
    )
    assert r.status_code == 403
    service.read_schedule.assert_not_called()


@pytest.mark.parametrize("role", ["student", "teacher", "parent"])
def test_missing_links_deny(role):
    with pytest.raises(ApiError):
        authorize_schedule(User("u", "u", (role,)), "101", "201", "301")
