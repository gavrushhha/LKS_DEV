"""Сквозные проверки журнала на выделенной PostgreSQL с отдельной сессией на запрос."""

import asyncio
import math
import os
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import User, get_current_user
from app.main import app, purge_expired_bulk_results
from app.models.grading_scale import GradingScale
from app.models.journal import AuditRecord, BulkRequestRecord, Grade, JournalStudent, Offering
from app.models.schedule_dictionary import ScheduleGroup

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("trusted_resource_access")]


@pytest.fixture
async def journal_http(monkeypatch):
    dsn = os.environ.get("LKS_T82_TEST_DSN")
    if not dsn:
        pytest.skip("Требуется отдельная БД LKS_T82_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and (url.database or "").endswith("_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    group, actor, scale = str(uuid4().int % 10**18), uuid4(), uuid4()
    offerings = [uuid4() for _ in range(21)]
    students = [uuid4() for _ in range(500)]
    try:
        async with sessions.begin() as session:
            session.add(ScheduleGroup(source_id=group, title="Группа"))
            session.add(GradingScale(id=scale, name=str(scale), values=["4", "5"]))
            await session.flush()
            session.add_all(
                JournalStudent(id=s, group_id=group, name=f"Студент {i}") for i, s in enumerate(students)
            )
            session.add_all(
                Offering(
                    id=o,
                    curriculum_unit_id=uuid4(),
                    period_id=uuid4(),
                    group_id=group,
                    grading_scale_id=scale,
                    teacher_id=actor,
                )
                for o in offerings
            )
        monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
        monkeypatch.setitem(
            app.dependency_overrides, get_current_user, lambda: User(str(actor), "test", ("teacher",))
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, sessions, group, actor, offerings, students
    finally:
        async with sessions.begin() as session:
            for model, predicate in [
                (
                    AuditRecord,
                    AuditRecord.entity_id.in_(select(Grade.id).where(Grade.offering_id.in_(offerings))),
                ),
                (BulkRequestRecord, BulkRequestRecord.offering_id.in_(offerings)),
                (Grade, Grade.offering_id.in_(offerings)),
                (Offering, Offering.id.in_(offerings)),
                (JournalStudent, JournalStudent.id.in_(students)),
                (ScheduleGroup, ScheduleGroup.source_id == group),
                (GradingScale, GradingScale.id == scale),
            ]:
                await session.execute(delete(model).where(predicate))
        await engine.dispose()


def item(sid, **changes):
    return {"student_id": str(sid), "value": "4", "grade_type": "current", **changes}


async def test_grade_workflow(journal_http, monkeypatch):
    client, sessions, group, actor, offerings, students = journal_http
    route = f"/api/v1/journal/offerings/{offerings[0]}/grades"
    bulk = route + ":bulk"
    a, b = students[:2]
    outsider = students[-1]
    async with sessions.begin() as session:
        record = await session.get(JournalStudent, outsider)
        record.group_id = "другая группа"
    payload = {"items": [item(a), item(outsider), item(b, comment="плохо\x00"), item(b)]}
    key = {"Idempotency-Key": str(uuid4())}
    result, concurrent = await asyncio.gather(
        client.post(bulk, json=payload, headers=key), client.post(bulk, json=payload, headers=key)
    )
    assert concurrent.status_code == 200 and concurrent.json() == result.json()
    assert result.status_code == 200, result.text
    assert result.json()["created"] == 2
    assert [(e["index"], e["code"]) for e in result.json()["errors"]] == [
        (1, "student_not_enrolled"),
        (2, "invalid_grade"),
    ]
    replay = await client.post(bulk, json=payload, headers=key)
    assert replay.json() == result.json()
    other_teacher = User(str(uuid4()), "test", ("teacher",))
    for user, visible in [
        (User(str(a), "test", ("student",)), {a}),
        (User(str(uuid4()), "test", ("parent",), schedule_child_ids=(str(b),)), {b}),
        (User(str(uuid4()), "test", ("curator",), schedule_group_ids=(group,)), {a, b}),
        (User(str(uuid4()), "test", ("curator",), schedule_group_ids=("other",)), set()),
        (other_teacher, set()),
        (User(str(uuid4()), "test", ("methodist",)), {a, b}),
        (User(str(actor), "test", ("teacher",)), {a, b}),
    ]:
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)  # noqa: B023
        response = await client.get(route)
        if not visible:
            assert response.status_code == 403, response.text
            continue
        assert response.status_code == 200, response.text
        assert {g["student"]["id"] for g in response.json()} == {str(s) for s in visible}
        for requested in (a, b):
            filtered = await client.get(route, params={"student_id": str(requested)})
            assert [g["student"]["id"] for g in filtered.json()] == (
                [str(requested)] if requested in visible else []
            )
    grade = next(g for g in response.json() if g["student"]["id"] == str(a))
    path = f"/api/v1/journal/grades/{grade['id']}"
    headers = {"If-Match": grade["etag"]}
    assert (
        await client.patch(path, headers=headers, json={"value": "5", "comment": "плохо\x00"})
    ).status_code == 400
    assert (await client.delete(path, params={"reason": "плохо\x00"})).status_code == 400
    updated = await client.patch(path, headers=headers, json={"value": "5"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["student"]["name"] == "Студент 0"
    assert updated.headers["etag"] == updated.json()["etag"] != grade["etag"]
    async with sessions() as session:
        row = await session.get(Grade, UUID(grade["id"]))
        assert row.value == "5" and row.deleted_at is None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(AuditRecord.entity_id == row.id, AuditRecord.action == "updated")
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.actor_id == actor)
            )
            == 3
        )
    # Без ключа каждый допустимый запрос исполняется самостоятельно.
    no_key = await client.post(bulk, json={"items": [item(students[2])]})
    assert no_key.status_code == 200 and no_key.json()["created"] == 1
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: other_teacher)
    assert (await client.post(bulk, json=payload, headers=key)).status_code == 403


async def test_bulk_500_p95(journal_http):
    client, _, _, _, offerings, students = journal_http
    payload = {"items": [item(s) for s in students]}
    samples = []
    for offering in offerings:
        url = f"/api/v1/journal/offerings/{offering}/grades:bulk"
        headers = {"Idempotency-Key": str(uuid4())}
        start = perf_counter()
        response = await client.post(url, json=payload, headers=headers)
        samples.append(perf_counter() - start)
        assert response.status_code == 200, response.text
        assert response.json()["created"] == 500 and not response.json()["errors"]
    measured = sorted(samples[1:])
    p95 = measured[math.ceil(0.95 * len(measured)) - 1]
    print(f"Bulk HTTP/ASGI + PostgreSQL, 500 inserts/request, warmup=1, n={len(measured)}, p95={p95:.3f}s")
    assert p95 <= 1.5


async def test_dev_grade_lifecycle(journal_http, monkeypatch):
    client, sessions, _, _, offerings, students = journal_http
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    client.headers["Authorization"] = "Bearer dev"
    route = f"/api/v1/journal/offerings/{offerings[0]}/grades"
    created = await client.post(
        route + ":bulk", json={"items": [item(students[0], comment="Первоначальный комментарий")]}
    )
    assert created.status_code == 200 and created.json()["created"] == 1
    (grade,) = (await client.get(route)).json()
    path = f"/api/v1/journal/grades/{grade['id']}"
    patched = await client.patch(path, headers={"If-Match": grade["etag"]}, json={"value": "5"})
    assert patched.status_code == 200 and patched.headers["etag"] != grade["etag"]
    assert patched.json()["comment"] == "Первоначальный комментарий"
    rejected = await client.patch(
        path, headers={"If-Match": patched.headers["etag"]}, json={"value": "4", "comment": None}
    )
    assert rejected.status_code == 400 and rejected.json()["code"] == "validation_error"
    assert (await client.get(route)).json() == [patched.json()]
    deleted = await client.delete(path, params={"reason": "Ошибка при вводе"})
    assert deleted.status_code == 204 and not deleted.content
    assert (await client.get(route)).json() == []
    async with sessions() as session:
        rows = await session.execute(
            select(AuditRecord.action, AuditRecord.actor_id).where(AuditRecord.entity_id == UUID(grade["id"]))
        )
        assert sorted(rows.all()) == [(action, UUID(int=0)) for action in ("created", "deleted", "updated")]


async def test_bulk_result_retention(journal_http):
    client, sessions, _, actor, offerings, students = journal_http
    route = f"/api/v1/journal/offerings/{offerings[0]}/grades:bulk"
    key = uuid4()
    headers = {"Idempotency-Key": str(key)}
    payload = {"items": [item(students[0])]}
    first = await client.post(route, json=payload, headers=headers)
    assert first.status_code == 200 and first.json()["created"] == 1
    for student in students[1:4]:
        response = await client.post(route, json={"items": [item(student)]})
        assert response.status_code == 200 and response.json()["created"] == 1
    async with sessions.begin() as session:
        assert list(
            await session.scalars(
                select(BulkRequestRecord.key).where(BulkRequestRecord.offering_id == offerings[0])
            )
        ) == [key]
        session.add_all(
            BulkRequestRecord(
                key=uuid4(),
                actor_id=actor,
                offering_id=oid,
                request_hash="expired",
                result={},
                expires_at=datetime.now(UTC) - timedelta(days=1),
            )
            for oid in offerings[:2]
        )
    _, replay1, replay2 = await asyncio.gather(
        purge_expired_bulk_results(sessions),
        client.post(route, json=payload, headers=headers),
        client.post(route, json=payload, headers=headers),
    )
    assert replay1.status_code == replay2.status_code == 200
    assert replay1.json() == replay2.json() == first.json()
    async with sessions() as session:
        assert list(
            await session.scalars(
                select(BulkRequestRecord.key).where(BulkRequestRecord.offering_id.in_(offerings))
            )
        ) == [key]


@pytest.mark.parametrize(
    ("bad", "valid_weight", "expected_weight"),
    [
        ({"weight": "1.00"}, {}, 1.0),
        ({"comment": None}, {"weight": 1.25}, 1.25),
        ({"weight": True}, {"weight": 2}, 2),
    ],
)
async def test_bulk_input_types_are_checked_per_item(journal_http, bad, valid_weight, expected_weight):
    client, _, _, _, offerings, students = journal_http
    route = f"/api/v1/journal/offerings/{offerings[0]}/grades"
    response = await client.post(
        route + ":bulk", json={"items": [item(students[0], **valid_weight), item(students[1], **bad)]}
    )
    assert response.status_code == 200
    result = response.json()
    assert result["applied"] == result["created"] == 1
    assert [(error["index"], error["code"]) for error in result["errors"]] == [(1, "invalid_grade")]
    grades = await client.get(route)
    assert grades.status_code == 200
    (grade,) = grades.json()
    assert grade["student"]["id"] == str(students[0]) and grade["weight"] == expected_weight
