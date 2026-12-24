"""Приёмка ИУП, учебных траекторий и read-only синхронизации на PostgreSQL."""

import asyncio
import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app
from app.models.courses import DisciplineOffering
from app.models.curriculum import IndividualPlan, PlanItem, TrajectoryAssignment
from app.models.journal import JournalStudent, Offering
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup
from app.schemas.curriculum import (
    CurriculumItemSnapshot,
    CurriculumOfferingKey,
    CurriculumSnapshot,
    ElectiveRule,
)
from app.services.curriculum import change_elective, complete_topic, get_plan
from app.services.curriculum_import import import_confirmed_plan
from app.services.curriculum_sync import sync_curriculum_plan
from app.services.trajectories import transition_trajectory
from app.source.tandem.client import TandemClient
from app.source.tandem.curriculum import TandemCurriculumSource

pytestmark = pytest.mark.integration
USER_YEAR = 2026


@pytest.fixture
async def sessions():
    """Подключиться к отдельной PostgreSQL с применёнными миграциями."""
    dsn = os.getenv("LKS_CURRICULUM_TEST_DSN")
    if not dsn:
        if os.getenv("LKS_RUN_INTEGRATION") == "1":
            pytest.fail("Требуется LKS_CURRICULUM_TEST_DSN для обязательных интеграционных проверок")
        pytest.skip("Требуется отдельная PostgreSQL в LKS_CURRICULUM_TEST_DSN")
    engine = create_async_engine(dsn)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def snapshot(sessions) -> CurriculumSnapshot:
    """Создать учебный план с лимитами и действующим окном записи."""
    now = datetime.now(UTC)
    discipline_id = str(uuid4().int % 10**17)
    async with sessions.begin() as session:
        session.add(ScheduleDiscipline(source_id=discipline_id, title="Дисциплина"))
    parts = (
        ("base", 40, 2, None, True),
        ("valid", 20, 1, "electives", None),
        ("hours", 50, 1, "electives", None),
        ("credits", 10, 3, "electives", None),
    )
    return CurriculumSnapshot(
        student_id=uuid4(),
        program_id=uuid4(),
        year=USER_YEAR,
        source_plan_id="example-plan",
        source_revision="example-revision",
        source_updated_at=now - timedelta(hours=1),
        max_hours=70,
        max_credits=Decimal("3"),
        electives_open_at=now - timedelta(days=1),
        electives_close_at=now + timedelta(days=1),
        elective_rules={"electives": ElectiveRule(minimum=1, maximum=1)},
        items=[
            CurriculumItemSnapshot(
                source_item_id=key,
                discipline_id=discipline_id,
                title=key,
                hours=hours,
                credits=Decimal(credits),
                elective_group=group,
                earned=earned,
                topics={"first": "Первая тема", "second": "Вторая тема"},
            )
            for key, hours, credits, group, earned in parts
        ],
    )


@pytest.fixture
async def bound_offering(sessions, snapshot: CurriculumSnapshot) -> Offering:
    """Создать реализацию с подтверждённым GUID дисциплины и группой студента."""
    group_id = str(uuid4().int % 10**17)
    unit_id = uuid4()
    offering = Offering(
        id=uuid4(), teacher_id=uuid4(), curriculum_unit_id=unit_id, period_id=uuid4(), group_id=group_id
    )
    async with sessions.begin() as session:
        discipline = await session.get(ScheduleDiscipline, snapshot.items[0].discipline_id)
        discipline.source_guid = str(unit_id).upper()
        session.add(ScheduleGroup(source_id=group_id, title="Группа"))
        await session.flush()
        session.add_all([JournalStudent(id=snapshot.student_id, name="Студент", group_id=group_id), offering])
    return offering


async def _plan(sessions, snapshot: CurriculumSnapshot) -> tuple[UUID, dict[str, UUID]]:
    async with sessions.begin() as session:
        plan_id = await import_confirmed_plan(session, snapshot)
        plan = await get_plan(session, plan_id)
        return plan_id, {item.title: item.id for item in plan.items}


async def _binding(sessions, offering):
    key = CurriculumOfferingKey(
        registry_id=offering.curriculum_unit_id, part_id=uuid4(), period_id=offering.period_id
    )
    async with sessions.begin() as session:
        session.add(
            DisciplineOffering(
                offering_id=offering.id,
                registry_id=key.registry_id,
                part_id=key.part_id,
                title="Дисциплина",
                active=True,
            )
        )
    return key


async def _events(session, *subjects: UUID) -> Counter[str]:
    result = await session.scalars(
        select(OutboxEvent.event_type).where(OutboxEvent.subject.in_([str(value) for value in subjects]))
    )
    return Counter(result)


def _auth(sessions, student: UUID, teacher: UUID):
    users = {
        "student": User(str(student), "student", ("student",)),
        "teacher": User(str(teacher), "teacher", ("teacher",)),
        "stranger": User(str(uuid4()), "stranger", ("student",)),
        "admin": User(str(uuid4()), "admin", ("admin",)),
    }
    app.state.db_sessions = sessions
    app.state.identity_provider = SimpleNamespace(authenticate=AsyncMock(side_effect=users.get))
    denied: set[str] = set()
    provider = AsyncMock(
        side_effect=lambda user_id, resource, resource_id, action: (
            resource != "gradebook" and action not in denied
        )
    )
    app.state.access_client = AccessClient(SimpleNamespace(has_access=provider))
    return provider, denied


async def test_student_curriculum_http(client, sessions, snapshot: CurriculumSnapshot) -> None:
    """Проверить окно, лимиты, отмену, отметку темы и изоляцию ИУП через API."""
    plan_id, items = await _plan(sessions, snapshot)
    _auth(sessions, snapshot.student_id, uuid4())
    student = {"Authorization": "Bearer student"}
    stranger = {"Authorization": "Bearer stranger"}
    base = f"/api/v1/curriculum/me/{plan_id}"
    url = f"/api/v1/curriculum/me?year={USER_YEAR}"
    assert (await client.get(url)).status_code == 401
    assert (await client.get(f"{base}/summary", headers=stranger)).status_code == 403
    initial = await client.get(url, headers=student)
    assert initial.status_code == 200
    assert initial.json()["workload"] == {
        "planned_hours": 40,
        "planned_credits": "2.00",
        "earned_hours": 40,
        "earned_credits": "2.00",
        "earned_complete": True,
    }

    for elective, code in (
        ("hours", "curriculum_hours_exceeded"),
        ("credits", "curriculum_credits_exceeded"),
    ):
        rejected = await client.post(f"{base}/electives/{items[elective]}/choose", headers=student)
        assert rejected.status_code == 400
        assert rejected.json()["code"] == code
    chosen_url = f"{base}/electives/{items['valid']}"
    foreign = await client.post(f"{chosen_url}/choose", headers=stranger)
    assert foreign.status_code == 403
    selected = await client.post(f"{chosen_url}/choose", headers=student)
    assert selected.status_code == 200
    assert selected.json() == {"plan_id": str(plan_id), "item_id": str(items["valid"]), "selected": True}
    assert (await client.get(f"{base}/summary", headers=student)).json() == {
        "planned_hours": 60,
        "planned_credits": "3.00",
        "earned_hours": 40,
        "earned_credits": "2.00",
        "earned_complete": False,
    }
    assert (await client.post(f"{chosen_url}/choose", headers=student)).json() == selected.json()
    cancelled = await client.post(f"{chosen_url}/cancel", headers=student)
    assert cancelled.json() == {"plan_id": str(plan_id), "item_id": str(items["valid"]), "selected": False}
    assert (await client.get(f"{base}/summary", headers=student)).json()["planned_hours"] == 40
    assert (await client.post(f"{chosen_url}/choose", headers=student)).status_code == 200

    complete = f"{base}/items/{items['valid']}/topics/complete"
    marked = await client.post(complete, params={"topic_id": "first"}, headers=student)
    assert marked.status_code == 200 and marked.json()["done_at"] is not None
    assert (
        await client.post(complete, params={"topic_id": "first"}, headers=student)
    ).json() == marked.json()
    assert (await client.post(complete, params={"topic_id": "missing"}, headers=student)).status_code == 404
    assert (await client.post(f"{chosen_url}/cancel", headers=student)).status_code == 200
    assert (await client.post(f"{chosen_url}/choose", headers=student)).status_code == 200
    assert (
        await client.post(complete, params={"topic_id": "first"}, headers=student)
    ).json() == marked.json()
    summary = await client.get(f"{base}/summary", headers=student)
    assert summary.json()["earned_hours"] == 40

    async with sessions.begin() as session:
        plan = await session.get(IndividualPlan, plan_id)
        plan.electives_open_at = datetime.now(UTC) - timedelta(days=2)
        plan.electives_close_at = datetime.now(UTC) - timedelta(days=1)
        assert await _events(session, plan_id) == {
            "curriculum.plan.imported": 1,
            "curriculum.electives.changed": 5,
            "curriculum.topic_progress.changed": 1,
        }
    closed = await client.post(f"{chosen_url}/choose", headers=student)
    assert closed.status_code == 409 and closed.json()["code"] == "elective_window_closed"


async def test_elective_write_without_plan_read(client, sessions, snapshot) -> None:
    """Исполнить выбор и отмену без раскрытия плана, тем, предложений и сводки."""
    plan_id, items = await _plan(sessions, snapshot)
    _, denied = _auth(sessions, snapshot.student_id, uuid4())
    denied.add("read")
    student = {"Authorization": "Bearer student"}
    path = f"/api/v1/curriculum/me/{plan_id}"
    assert (await client.get(f"/api/v1/curriculum/me?year={USER_YEAR}", headers=student)).status_code == 403
    assert (await client.get(f"{path}/summary", headers=student)).status_code == 403

    item_id = items["valid"]
    for action, selected in (("choose", True), ("cancel", False)):
        url = f"{path}/electives/{item_id}/{action}"
        for _ in range(2):
            response = await client.post(url, headers=student)
            assert response.status_code == 200
            assert response.json() == {"plan_id": str(plan_id), "item_id": str(item_id), "selected": selected}

    async with sessions.begin() as session:
        assert await _events(session, plan_id) == {
            "curriculum.plan.imported": 1,
            "curriculum.electives.changed": 2,
        }


async def test_whole_elective_packages_and_facultative_load(client, sessions, snapshot) -> None:
    """Выбрать и удалить комплект атомарно, считая его целиком и не начисляя факультатив."""
    initial = snapshot.items[0]
    candidates = [
        CurriculumItemSnapshot(
            source_item_id=f"{option}-{index}",
            discipline_id=initial.discipline_id,
            title=f"{option}-{index}",
            hours=hours,
            credits=Decimal("0.50"),
            elective_group="electives",
            elective_option=option,
        )
        for option, hours in (("first", 10), ("second", 5), ("large", 20))
        for index in (1, 2)
    ]
    faculty = CurriculumItemSnapshot(
        source_item_id="extra",
        discipline_id=initial.discipline_id,
        title="Факультатив",
        hours=50,
        credits=Decimal(2),
        kind="facultative",
        earned=True,
    )
    snapshot.items = [initial, faculty, *candidates]
    plan_id, items = await _plan(sessions, snapshot)
    _auth(sessions, snapshot.student_id, uuid4())
    student = {"Authorization": "Bearer student"}
    api = f"/api/v1/curriculum/me/{plan_id}"

    heavy = await client.post(f"{api}/electives/{items['large-1']}/choose", headers=student)
    assert heavy.status_code == 400 and heavy.json()["code"] == "curriculum_hours_exceeded"
    chosen = await client.post(f"{api}/electives/{items['first-2']}/choose", headers=student)
    assert chosen.status_code == 200 and chosen.json() == {
        "plan_id": str(plan_id),
        "item_id": str(items["first-2"]),
        "selected": True,
    }
    assert (
        await client.post(f"{api}/electives/{items['first-1']}/choose", headers=student)
    ).status_code == 200
    blocked = await client.post(f"{api}/electives/{items['second-1']}/choose", headers=student)
    assert blocked.status_code == 400 and blocked.json()["code"] == "elective_count_out_of_range"
    async with sessions.begin() as session:
        plan = await get_plan(session, plan_id)
        assert {item.title for item in plan.items if item.included} == {"base", "first-1", "first-2"}
        assert (plan.workload.planned_hours, plan.workload.earned_hours) == (60, 40)
        assert (plan.workload.planned_credits, plan.workload.earned_credits) == (Decimal(3), Decimal(2))
        newer = snapshot.model_copy(
            update={
                "items": [
                    *snapshot.items,
                    candidates[0].model_copy(
                        update={"source_item_id": "extra-component", "credits": Decimal(0)}
                    ),
                ],
                "source_revision": "new-variant-members",
                "source_updated_at": datetime.now(UTC),
            }
        )
        with pytest.raises(ApiError) as incompatible:
            await import_confirmed_plan(session, newer)
        assert incompatible.value.code == "curriculum_snapshot_conflict"

    assert (
        await client.post(f"{api}/electives/{items['first-1']}/cancel", headers=student)
    ).status_code == 200
    assert (
        await client.post(f"{api}/electives/{items['first-2']}/cancel", headers=student)
    ).status_code == 200
    async with sessions.begin() as session:
        assert {item.title for item in (await get_plan(session, plan_id)).items if item.included} == {"base"}
        assert await _events(session, plan_id) == {
            "curriculum.plan.imported": 1,
            "curriculum.electives.changed": 2,
        }


async def test_trajectory_workflow_and_scope_without_offering(client, sessions, snapshot) -> None:
    """Проверить назначение без offering, переходы, отражение и актуальность области."""
    plan_id, items = await _plan(sessions, snapshot)
    teacher_id = uuid4()
    provider, denied = _auth(sessions, snapshot.student_id, teacher_id)
    student = {"Authorization": "Bearer student"}
    teacher = {"Authorization": "Bearer teacher"}
    stranger = {"Authorization": "Bearer stranger"}
    admin = {"Authorization": "Bearer admin"}
    base = "/api/v1/trajectories/assignments"
    body = {
        "plan_id": str(plan_id),
        "item_id": str(items["base"]),
        "kind": "topic",
        "payload": {"title": "Проект", r"\u0000": [{r"\u0000": r"\u0000"}]},
    }

    denied.add("trajectory_teach")
    assert (await client.post(base, json=body, headers=teacher)).status_code == 403
    denied.remove("trajectory_teach")
    assert (await client.post(base, json=body, headers=admin)).status_code == 403
    provider.side_effect = TimeoutError()
    assert (await client.post(base, json=body, headers=teacher)).status_code == 503
    provider.side_effect = lambda user_id, resource, resource_id, action: (
        resource != "gradebook" and action not in denied
    )

    for invalid in ({"nested": [{"\0": "тема"}]}, {"nested": ["\0"]}, {"text": "а" * 32768}):
        response = await client.post(base, json={**body, "payload": invalid}, headers=teacher)
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"

    draft = await client.post(base, json=body, headers=teacher)
    assert draft.status_code == 201 and draft.json()["status"] == "draft"
    assert draft.json()["payload"] == body["payload"]
    assignment_id = UUID(draft.json()["id"])
    path = f"{base}/{assignment_id}"
    assert (await client.post(f"{path}/accept", headers=student)).status_code == 422
    assert (await client.post(f"{path}/propose", headers=teacher)).json()["status"] == "proposed"
    plan_url = f"/api/v1/curriculum/me?year={USER_YEAR}"
    before = next(
        item
        for item in (await client.get(plan_url, headers=student)).json()["items"]
        if item["title"] == "base"
    )
    assert before["trajectory_proposals"][0]["id"] == str(assignment_id)
    assert before["trajectory_proposals"][0]["payload"] == body["payload"]
    assert before["trajectory_ids"] == []
    assert (await client.post(f"{path}/accept", headers=stranger)).status_code == 403
    accepted = await client.post(f"{path}/accept", headers=student)
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"
    assert (await client.post(f"{path}/accept", headers=student)).json() == accepted.json()
    assert (await client.post(f"{path}/reject", headers=student)).status_code == 422
    after = next(
        item
        for item in (await client.get(plan_url, headers=student)).json()["items"]
        if item["title"] == "base"
    )
    assert after["trajectory_ids"] == [str(assignment_id)]
    assert after["trajectory_proposals"] == []

    done = await client.post(
        f"/api/v1/curriculum/me/{plan_id}/items/{items['base']}/topics/complete?topic_id=first",
        headers=student,
    )
    assert done.status_code == 200
    progress = await client.get(f"{path}/progress", headers=teacher)
    assert progress.status_code == 200 and progress.json()["gradebook"] is None
    assert progress.json()["topics"][0]["done_at"] is not None
    assert (await client.get(f"{path}/progress", headers=student)).status_code == 403
    denied.add("trajectory_teach")
    assert (await client.get(f"{path}/progress", headers=teacher)).status_code == 403

    async with sessions.begin() as session:
        assignment = await session.get(TrajectoryAssignment, assignment_id)
        await transition_trajectory(session, assignment, teacher_id, "active")
        final = await transition_trajectory(session, assignment, teacher_id, "closed")
        assert [step.to_status for step in final.history] == [
            "draft",
            "proposed",
            "accepted",
            "active",
            "closed",
        ]
        assert await _events(session, assignment_id) == {
            "curriculum.trajectory.assigned": 1,
            "curriculum.trajectory.transitioned": 4,
        }


async def test_bound_offering_cannot_use_unbound_access(client, sessions, snapshot, bound_offering) -> None:
    """Проверить живую связь offering и группы студента, когда offering известен."""
    teacher_id = uuid4()
    offering_id = bound_offering.id
    snapshot.items[0].offering_id = offering_id
    plan_id, items = await _plan(sessions, snapshot)
    _, denied = _auth(sessions, snapshot.student_id, teacher_id)
    teacher = {"Authorization": "Bearer teacher"}
    body = {"plan_id": str(plan_id), "item_id": str(items["base"]), "kind": "topic"}
    url = "/api/v1/trajectories/assignments"
    assert (await client.post(url, json=body, headers=teacher)).status_code == 403
    async with sessions.begin() as session:
        offering = await session.get(Offering, offering_id)
        offering.teacher_id = teacher_id
    denied.add("trajectory_teach")
    created = await client.post(url, json=body, headers=teacher)
    assert created.status_code == 201
    progress = await client.get(f"{url}/{created.json()['id']}/progress", headers=teacher)
    assert progress.status_code == 200 and progress.json()["gradebook"] is None
    async with sessions.begin() as session:
        student = await session.get(JournalStudent, snapshot.student_id)
        student.group_id = None
    assert (await client.get(f"{url}/{created.json()['id']}/progress", headers=teacher)).status_code == 403


async def test_progress_reads_topics_and_marks_from_one_plan_revision(
    client, sessions, snapshot, bound_offering
) -> None:
    """Вернуть темы и отметки из редакции, зафиксированной до блокировки чтения."""
    snapshot.items[0].offering_id = bound_offering.id
    snapshot.items[0].topics = {"first": "Прежняя тема"}
    plan_id, items = await _plan(sessions, snapshot)
    provider, denied = _auth(sessions, snapshot.student_id, bound_offering.teacher_id)
    teacher = {"Authorization": "Bearer teacher"}
    url = "/api/v1/trajectories/assignments"
    item_id = items["base"]
    created = await client.post(
        url, json={"plan_id": str(plan_id), "item_id": str(item_id), "kind": "topic"}, headers=teacher
    )
    assert created.status_code == 201
    assignment_id = created.json()["id"]
    progress_url = f"{url}/{assignment_id}/progress"
    scope_started = asyncio.Event()
    scope_can_finish = asyncio.Event()

    async def has_access(user_id, resource, resource_id, action):
        if (resource, resource_id, action) == ("trajectory_assignment", assignment_id, "read"):
            scope_started.set()
            await scope_can_finish.wait()
        return resource != "gradebook" and action not in denied

    provider.side_effect = has_access
    newer = snapshot.model_copy(deep=True)
    newer.source_revision = "updated-topics"
    newer.source_updated_at += timedelta(seconds=1)
    newer.items[0].topics = {"first": "Уточнённая тема", "second": "Новая тема"}
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        progress = tasks.create_task(client.get(progress_url, headers=teacher))
        await scope_started.wait()
        async with sessions.begin() as session:
            assert await import_confirmed_plan(session, newer) == plan_id
        async with sessions.begin() as session:
            marks = [
                await complete_topic(session, plan_id, item_id, topic_id) for topic_id in ("first", "second")
            ]
        scope_can_finish.set()

    response = progress.result()
    assert response.status_code == 200
    payload = response.json()
    assert [
        (topic["topic_id"], topic["title"], datetime.fromisoformat(topic["done_at"]))
        for topic in payload["topics"]
    ] == [(mark.topic_id, mark.title, mark.done_at) for mark in marks]
    assert payload["gradebook"] is None
    provider.assert_any_await(str(bound_offering.teacher_id), "gradebook", str(snapshot.student_id), "read")

    provider.reset_mock()
    denied.add("read")
    response = await client.get(progress_url, headers=teacher)
    assert response.status_code == 403 and response.json()["code"] == "insufficient_scope"
    provider.assert_awaited_once_with(
        str(bound_offering.teacher_id), "trajectory_assignment", assignment_id, "read"
    )


@pytest.mark.parametrize("schema", ["education", "public"])
@pytest.mark.parametrize("automatic", [True, False])
async def test_cached_bound_plan_checks_current_discipline(
    client, sessions, snapshot, bound_offering, monkeypatch, schema, automatic
) -> None:
    """Использовать сохранённый план только при подтверждённой связке с дисциплиной."""
    if automatic:
        snapshot.items[0].offering_key = await _binding(sessions, bound_offering)
    else:
        snapshot.items[0].offering_id = bound_offering.id
    discipline_id = snapshot.items[0].discipline_id
    schema_options = {"schema_translate_map": {"education": schema}}
    if schema == "public":
        async with sessions.begin() as session:
            await session.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS public.schedule_discipline "
                    "(LIKE education.schedule_discipline INCLUDING ALL)"
                )
            )
            await session.execute(
                insert(ScheduleDiscipline).values(
                    source_id=discipline_id,
                    source_guid=str(bound_offering.curriculum_unit_id),
                    title="Публичный справочник",
                ),
                execution_options=schema_options,
            )
    monkeypatch.setattr(settings, "dictionary_db_schema", schema)
    plan_id, items = await _plan(sessions, snapshot)
    provider, _ = _auth(sessions, snapshot.student_id, bound_offering.teacher_id)
    response = await client.get(
        f"/api/v1/curriculum/me?year={USER_YEAR}", headers={"Authorization": "Bearer student"}
    )
    base = next(row for row in response.json()["items"] if row["title"] == "base")
    assert base["offering_id"] == str(bound_offering.id) and "offering_key" not in base
    teacher = {"Authorization": "Bearer teacher"}
    url = "/api/v1/trajectories/assignments"
    body = {"plan_id": str(plan_id), "item_id": str(items["base"]), "kind": "topic"}
    source = SimpleNamespace(kind="view", read_curriculum=AsyncMock(return_value=None))
    async with sessions.begin() as session:
        cached = await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year)
        assert (cached.status, cached.plan_id) == ("cached", plan_id)
    created = await client.post(url, json=body, headers=teacher)
    assert created.status_code == 201
    assignment_id = UUID(created.json()["id"])
    assert (await client.get(f"{url}/{assignment_id}/progress", headers=teacher)).status_code == 200

    if automatic:
        for active, group in [(False, bound_offering.group_id), (True, None)]:
            async with sessions.begin() as session:
                (await session.get(DisciplineOffering, bound_offering.id)).active = active
                (await session.get(JournalStudent, snapshot.student_id)).group_id = group
            async with sessions.begin() as session:
                assert await import_confirmed_plan(session, snapshot) == plan_id
            assert (await client.post(url, json=body, headers=teacher)).status_code == 403
            assert (await client.get(f"{url}/{assignment_id}/progress", headers=teacher)).status_code == 403
        async with sessions.begin() as session:
            (await session.get(JournalStudent, snapshot.student_id)).group_id = bound_offering.group_id

    source.read_curriculum.return_value = snapshot
    for source_guid in (None, str(uuid4())):
        async with sessions.begin() as session:
            await session.execute(
                update(ScheduleDiscipline)
                .where(ScheduleDiscipline.source_id == discipline_id)
                .values(source_guid=source_guid),
                execution_options=schema_options,
            )
        async with sessions.begin() as session:
            assert await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year) == cached
        provider.reset_mock()
        for response in (
            await client.post(url, json=body, headers=teacher),
            await client.post(f"{url}/{assignment_id}/propose", headers=teacher),
            await client.get(f"{url}/{assignment_id}/progress", headers=teacher),
        ):
            assert response.status_code == 403 and response.json()["code"] == "insufficient_scope"
        assert all(call.args[-1] != "trajectory_teach" for call in provider.call_args_list)

    async with sessions.begin() as session:
        plan = await session.get(IndividualPlan, plan_id)
        item = await session.get(PlanItem, items["base"])
        assigned = await session.scalars(
            select(TrajectoryAssignment).where(TrajectoryAssignment.plan_id == plan_id)
        )
        assert plan.source_revision == snapshot.source_revision
        assert item.offering_id == bound_offering.id
        assert [(assignment.id, assignment.status) for assignment in assigned] == [(assignment_id, "draft")]
        assert await _events(session, plan_id, assignment_id) == {
            "curriculum.plan.imported": 1,
            "curriculum.trajectory.assigned": 1,
        }


async def _another_teacher(session, key, group_id):
    duplicate = Offering(
        id=uuid4(),
        teacher_id=uuid4(),
        curriculum_unit_id=key.registry_id,
        period_id=key.period_id,
        group_id=group_id,
    )
    session.add(duplicate)
    await session.flush()
    session.add(
        DisciplineOffering(
            offering_id=duplicate.id,
            registry_id=key.registry_id,
            part_id=key.part_id,
            title="Дисциплина",
            active=True,
        )
    )


@pytest.mark.parametrize(
    "case", ["group", "inactive", "registry", "part", "period", "unit", "ambiguous", "second_teacher"]
)
async def test_no_speculative_offering(sessions, snapshot, bound_offering, case) -> None:
    """Оставить дисциплину без реализации при расхождении ключей или нескольких преподавателях."""
    key = await _binding(sessions, bound_offering)
    snapshot.items[0].offering_key = key
    if case == "second_teacher":
        await _plan(sessions, snapshot)
    async with sessions.begin() as session:
        if case == "group":
            student = await session.get(JournalStudent, snapshot.student_id)
            student.group_id = str(uuid4().int % 10**17)
        elif case == "inactive":
            binding = await session.get(DisciplineOffering, bound_offering.id)
            binding.active = False
        elif case == "unit":
            offering = await session.get(Offering, bound_offering.id)
            offering.curriculum_unit_id = uuid4()
        elif case in {"ambiguous", "second_teacher"}:
            await _another_teacher(session, key, bound_offering.group_id)
        else:
            setattr(key, f"{case}_id", uuid4())
    plan_id, _ = await _plan(sessions, snapshot)
    async with sessions.begin() as session:
        expected = {"base": bound_offering.id} if case == "second_teacher" else {}
        items = (await get_plan(session, plan_id)).items
        assert {item.title: item.offering_id for item in items if item.offering_id} == expected


async def test_import_refreshes_retained_links(sessions, snapshot, bound_offering) -> None:
    """Не заменить подтверждённую в другой сессии связь из-за устаревшего состояния строки."""
    plan_id, items = await _plan(sessions, snapshot)
    key = await _binding(sessions, bound_offering)
    snapshot.items[0].offering_key = key
    async with sessions() as first:
        async with first.begin():
            stale = await first.get(PlanItem, items["base"])
            assert stale.offering_id is None
        async with sessions.begin() as second:
            assert await import_confirmed_plan(second, snapshot) == plan_id
        async with sessions.begin() as second:
            (await second.get(DisciplineOffering, bound_offering.id)).active = False
            await _another_teacher(second, key, bound_offering.group_id)
        async with first.begin():
            assert await import_confirmed_plan(first, snapshot) == plan_id
            assert stale.offering_id == bound_offering.id
    async with sessions.begin() as session:
        assert (await session.get(PlanItem, items["base"])).offering_id == bound_offering.id


async def test_import_rejects_mismatched_offering(sessions, snapshot, bound_offering) -> None:
    """Отклонить несогласованный снимок без сохранения плана или нового события."""
    async with sessions.begin() as session:
        discipline = await session.get(ScheduleDiscipline, snapshot.items[0].discipline_id)
        discipline.source_guid = str(uuid4())

    older = snapshot.source_updated_at
    bad = snapshot.model_copy(deep=True)
    bad.source_revision = "mismatched-offering"
    bad.source_updated_at = older + timedelta(seconds=1)
    bad.items[0].offering_id = bound_offering.id
    bad.items[0].title = "Изменённое название"
    source = SimpleNamespace(kind="view", read_curriculum=AsyncMock(return_value=bad))

    async with sessions.begin() as session:
        imported = (
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == "curriculum.plan.imported")
        )
        before = await session.scalar(imported)
        with pytest.raises(ApiError) as rejected:
            await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year)
        assert rejected.value.status_code == 422 and rejected.value.code == "invalid_curriculum_offering"
        assert (
            await session.scalar(
                select(IndividualPlan.id).where(IndividualPlan.student_id == snapshot.student_id)
            )
            is None
        )
        assert await session.scalar(imported) == before

    plan_id, items = await _plan(sessions, snapshot)
    async with sessions.begin() as session:
        cached = await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year)
        assert (cached.status, cached.plan_id) == ("cached", plan_id)
        plan = await session.get(IndividualPlan, plan_id)
        item = await session.get(PlanItem, items["base"])
        assert plan.source_revision == snapshot.source_revision and plan.source_updated_at == older
        assert (item.offering_id, item.title) == (None, "base")
        assert await _events(session, plan_id) == {"curriculum.plan.imported": 1}


async def test_refresh_adds_confirmed_offering_to_unassigned_item(sessions, snapshot, bound_offering) -> None:
    """Дополнить связь, сохранив ID элемента, и запретить смену установленной реализации."""
    plan_id, items = await _plan(sessions, snapshot)
    newer = snapshot.model_copy(deep=True)
    newer.source_revision = "linked"
    newer.source_updated_at += timedelta(seconds=1)
    newer.items[0].offering_id = bound_offering.id
    newer.items[0].topics["new"] = "Новая тема"
    newer.items[0].earned = False
    async with sessions.begin() as session:
        assert await import_confirmed_plan(session, newer) == plan_id
        item = await session.get(PlanItem, items["base"])
        assert (item.offering_id, item.topics, item.earned) == (
            bound_offering.id,
            newer.items[0].topics,
            False,
        )
        replacement_id = uuid4()
        session.add(
            Offering(
                id=replacement_id,
                teacher_id=bound_offering.teacher_id,
                curriculum_unit_id=bound_offering.curriculum_unit_id,
                period_id=uuid4(),
                group_id=bound_offering.group_id,
            )
        )

    for changed_id in (None, replacement_id):
        changed = newer.model_copy(deep=True)
        changed.source_revision = "incompatible-link"
        changed.source_updated_at += timedelta(seconds=1)
        changed.items[0].offering_id = changed_id
        async with sessions.begin() as session:
            with pytest.raises(ApiError) as conflict:
                await import_confirmed_plan(session, changed)
            assert conflict.value.code == "curriculum_snapshot_conflict"
            plan = await session.get(IndividualPlan, plan_id)
            item = await session.get(PlanItem, items["base"])
            assert plan.source_revision == "linked" and item.offering_id == bound_offering.id
            assert await _events(session, plan_id) == {
                "curriculum.plan.imported": 1,
                "curriculum.plan.refreshed": 1,
            }


async def test_refresh_preserves_scope_of_existing_assignment(
    client, sessions, snapshot, bound_offering
) -> None:
    """Сохранить прежнюю область назначения при получении новой связи элемента."""
    plan_id, items = await _plan(sessions, snapshot)
    _auth(sessions, snapshot.student_id, bound_offering.teacher_id)
    created = await client.post(
        "/api/v1/trajectories/assignments",
        headers={"Authorization": "Bearer teacher"},
        json={"plan_id": str(plan_id), "item_id": str(items["base"]), "kind": "topic"},
    )
    assert created.status_code == 201
    newer = snapshot.model_copy(deep=True)
    newer.source_revision = "linked-after-assignment"
    newer.source_updated_at += timedelta(seconds=1)
    newer.items[0].offering_id = bound_offering.id
    async with sessions.begin() as session:
        with pytest.raises(ApiError) as conflict:
            await import_confirmed_plan(session, newer)
        assert conflict.value.code == "curriculum_snapshot_conflict"
        item = await session.get(PlanItem, items["base"])
        assert item.offering_id is None
        assert await _events(session, plan_id) == {"curriculum.plan.imported": 1}

    snapshot.items[0].offering_key = await _binding(sessions, bound_offering)
    async with sessions.begin() as session:
        assert await import_confirmed_plan(session, snapshot) == plan_id
        assert (await session.get(PlanItem, items["base"])).offering_id is None


async def test_concurrent_imports(sessions, snapshot) -> None:
    """Сохранить один активный план при одновременных повторных импортах."""

    async def import_snapshot() -> UUID:
        async with sessions.begin() as session:
            return await import_confirmed_plan(session, snapshot)

    first, second = await asyncio.gather(import_snapshot(), import_snapshot())
    assert first == second
    async with sessions.begin() as session:
        assert await _events(session, first) == {"curriculum.plan.imported": 1}
        other_program = snapshot.model_copy(update={"program_id": uuid4()})
        with pytest.raises(ApiError) as conflict:
            await import_confirmed_plan(session, other_program)
        assert conflict.value.code == "curriculum_snapshot_conflict"


async def test_sync_serializes_source_reads_before_first_plan_exists(sessions, snapshot) -> None:
    """Удержать второй синк до фиксации первого снимка, включая пустой кэш."""
    first_read_started = asyncio.Event()
    release_first_read = asyncio.Event()
    first_written = asyncio.Event()
    release_first_commit = asyncio.Event()
    second_read_started = asyncio.Event()
    second_pid = asyncio.get_running_loop().create_future()
    newer = snapshot.model_copy(
        update={
            "source_revision": "newer",
            "source_updated_at": datetime.now(UTC),
            "max_hours": snapshot.max_hours + 1,
        }
    )

    async def read_first(student_id, year):
        first_read_started.set()
        await release_first_read.wait()
        return snapshot

    async def read_second(student_id, year):
        second_read_started.set()
        return newer

    async def synchronize_first():
        async with sessions.begin() as session:
            result = await sync_curriculum_plan(
                session,
                SimpleNamespace(read_curriculum=read_first, kind="view"),
                snapshot.student_id,
                snapshot.year,
            )
            first_written.set()
            await release_first_commit.wait()
            return result

    async def synchronize_second():
        async with sessions.begin() as session:
            second_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            return await sync_curriculum_plan(
                session,
                SimpleNamespace(read_curriculum=read_second, kind="view"),
                snapshot.student_id,
                snapshot.year,
            )

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        first_task = tasks.create_task(synchronize_first())
        await first_read_started.wait()
        second_task = tasks.create_task(synchronize_second())
        waiter = await second_pid
        async with sessions() as observer:
            while not await observer.scalar(  # noqa: ASYNC110
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE pid=:pid AND locktype='advisory' AND NOT granted)"
                ),
                {"pid": waiter},
            ):
                await asyncio.sleep(0.02)
        assert not second_read_started.is_set()
        release_first_read.set()
        await first_written.wait()
        assert not second_read_started.is_set()
        release_first_commit.set()

    first, second = first_task.result(), second_task.result()
    assert first.plan_id == second.plan_id and first.status == second.status == "current"
    async with sessions.begin() as session:
        plan = await session.get(IndividualPlan, first.plan_id)
        assert plan.source_revision == "newer"
        assert await _events(session, plan.id) == {
            "curriculum.plan.imported": 1,
            "curriculum.plan.refreshed": 1,
        }


async def test_import_reads_configured_public_catalog(sessions, snapshot, monkeypatch) -> None:
    """Принять дисциплину из public и отклонить отсутствующую в выбранном справочнике."""
    public_id = str(uuid4().int % 10**17)
    async with sessions.begin() as session:
        await session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS public.schedule_discipline "
                "(LIKE education.schedule_discipline INCLUDING ALL)"
            )
        )
        await session.execute(
            insert(ScheduleDiscipline).values(source_id=public_id, title="Публичный справочник"),
            execution_options={"schema_translate_map": {"education": "public"}},
        )
    public_snapshot = snapshot.model_copy(deep=True)
    for item in public_snapshot.items:
        item.discipline_id = public_id

    monkeypatch.setattr(settings, "dictionary_db_schema", "education")
    async with sessions.begin() as session:
        with pytest.raises(ApiError) as wrong_schema:
            await import_confirmed_plan(session, public_snapshot)
        assert wrong_schema.value.code == "invalid_curriculum_discipline"

    monkeypatch.setattr(settings, "dictionary_db_schema", "public")
    plan_id, _ = await _plan(sessions, public_snapshot)
    async with sessions.begin() as session:
        plan = await get_plan(session, plan_id)
        assert {item.discipline_id for item in plan.items} == {public_id}
        education_snapshot = snapshot.model_copy(update={"student_id": uuid4()})
        with pytest.raises(ApiError) as unknown:
            await import_confirmed_plan(session, education_snapshot)
        assert unknown.value.code == "invalid_curriculum_discipline"
        changed = snapshot.model_copy(
            update={
                "source_revision": "invalid-new-revision",
                "source_updated_at": datetime.now(UTC),
            }
        )
        with pytest.raises(ApiError) as bad_update:
            await import_confirmed_plan(session, changed)
        assert bad_update.value.code == "invalid_curriculum_discipline"
        assert await get_plan(session, plan_id) == plan


async def test_new_source_revision_preserves_choices_and_marks(sessions, snapshot) -> None:
    """Обновить нагрузку и сохранить локальные факты при изменении снимка."""
    plan_id, items = await _plan(sessions, snapshot)
    elective_id = items["valid"]
    async with sessions.begin() as session:
        await change_elective(session, plan_id, elective_id, choose=True)
        completed = await complete_topic(session, plan_id, elective_id, "first")
    confirmed_at = datetime.now(UTC)
    repeat = snapshot.model_copy(update={"source_updated_at": confirmed_at})
    async with sessions.begin() as session:
        assert await import_confirmed_plan(session, repeat) == plan_id
        out_of_order = snapshot.model_copy(
            update={
                "source_revision": "out-of-order",
                "source_updated_at": confirmed_at - timedelta(seconds=1),
            }
        )
        with pytest.raises(ApiError) as stale:
            await import_confirmed_plan(session, out_of_order)
        assert stale.value.code == "curriculum_snapshot_conflict"
    newer = snapshot.model_copy(deep=True)
    newer.source_updated_at = confirmed_at + timedelta(seconds=1)
    newer.source_revision = "second-revision"
    elective = next(item for item in newer.items if item.source_item_id == "valid")
    elective.hours = 30
    elective.earned = True
    async with sessions.begin() as session:
        assert await import_confirmed_plan(session, newer) == plan_id
        view = await get_plan(session, plan_id)
        refreshed = next(item for item in view.items if item.id == elective_id)
        assert refreshed.included and refreshed.topics[0].done_at == completed.done_at
        assert view.workload.planned_hours == view.max_hours == view.workload.earned_hours == 70
        assert view.workload.planned_credits == view.workload.earned_credits == Decimal("3")
        with pytest.raises(ApiError) as old:
            await import_confirmed_plan(session, snapshot)
        assert old.value.code == "curriculum_snapshot_conflict"

        elective.topics.pop("first")
        newer.source_updated_at += timedelta(seconds=1)
        newer.source_revision = "incompatible-revision"
        with pytest.raises(ApiError) as incompatible:
            await import_confirmed_plan(session, newer)
        assert incompatible.value.code == "curriculum_snapshot_conflict"
        assert await get_plan(session, plan_id) == view
        assert (await _events(session, plan_id))["curriculum.plan.refreshed"] == 1


async def test_read_only_source_and_local_fallback(sessions, snapshot, bound_offering, monkeypatch) -> None:
    """Сверить ограниченное чтение, повтор и резерв при недоступном представлении."""
    schema = f"curriculum_test_{uuid4().hex[:12]}"
    payload = snapshot.model_dump(mode="json")
    key = await _binding(sessions, bound_offering)
    payload["items"][0]["offering_key"] = key.model_dump(mode="json")
    async with sessions.begin() as session:
        await session.execute(text(f"CREATE SCHEMA {schema}"))
        await session.execute(
            text(f"CREATE TABLE {schema}.payloads (student_id uuid, year integer, snapshot jsonb)")
        )
        await session.execute(
            text(
                f"INSERT INTO {schema}.payloads VALUES (:student_id, :year, CAST(:snapshot AS jsonb))"  # noqa: S608
            ),
            {
                "student_id": snapshot.student_id,
                "year": snapshot.year,
                "snapshot": json.dumps(payload),
            },
        )
        await session.execute(
            text(
                f"CREATE VIEW {schema}.plans AS SELECT * FROM {schema}.payloads "  # noqa: S608
                "WHERE current_setting('transaction_read_only') = 'on'"
            )
        )
    monkeypatch.setattr(settings, "tandem_db_dsn", SecretStr(os.environ["LKS_CURRICULUM_TEST_DSN"]))
    tandem = TandemClient()
    source = TandemCurriculumSource(tandem, f"{schema}.plans")
    try:
        async with sessions.begin() as session:
            current = await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year)
        assert current.status == "current" and current.plan_id is not None
        async with sessions.begin() as session:
            assert await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year) == current
            items = (await get_plan(session, current.plan_id)).items
            assert {item.title: item.offering_id for item in items if item.offering_id} == {
                "base": bound_offering.id
            }
            assert await _events(session, current.plan_id) == {"curriculum.plan.imported": 1}
            await session.execute(text(f"DROP VIEW {schema}.plans"))
        async with sessions.begin() as session:
            cached = await sync_curriculum_plan(session, source, snapshot.student_id, snapshot.year)
            assert cached.status == "cached" and cached.plan_id == current.plan_id
            with pytest.raises(ApiError) as unavailable:
                await sync_curriculum_plan(session, source, uuid4(), snapshot.year)
            assert unavailable.value.status_code == 503
    finally:
        await tandem.close()
        async with sessions.begin() as session:
            await session.execute(text(f"DROP SCHEMA {schema} CASCADE"))
