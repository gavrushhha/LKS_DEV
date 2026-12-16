"""Согласованные области руководителей, отзыв и работа с контрольными элементами."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from test_grading_management_postgres import action, assign_edit
from test_grading_management_postgres import management as management
from test_grading_management_postgres import prepared as prepared
from test_grading_management_postgres import world as world

from app.domain.brs import AVERAGE_SCRIPT
from app.models.journal import Attendance, Grade, Lesson
from app.models.outbox import OutboxEvent
from app.services.grading_rule_import import GradingRuleImporter
from app.source.tandem.grading_rules import EVENTS_SQL, GradingRuleSource

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("role", ["program_head", "department_staff"])
@pytest.mark.parametrize("zone,denied,expected", [(True, False, 200), (False, False, 403), (True, True, 403)])
async def test_managers_use_only_trusted_offering_scope(client, management, role, zone, denied, expected):
    """Разрешить настройку точной дисциплины без доверия к обычным группам и одной роли."""
    management.login(role, zone=zone, deny=("assign",) if denied else ())
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == expected, response.text
    read = await client.get(management.path)
    assert read.status_code == (200 if zone else 403)
    templates = await client.get(management.path + "/templates")
    assert templates.status_code == (200 if zone else 403)


async def test_recall_preserves_active_rules_and_requires_new_approval(client, management):
    """Сохранить действующую формулу после отзыва и запретить apply без нового согласования."""
    identifier, body = await assign_edit(client, management)
    await action(client, management, identifier, "submit")
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    assert (await action(client, management, identifier, "apply")).status_code == 200
    before = (await client.get(management.path)).json()["rules"]
    assert (await client.patch(management.path, json=body)).status_code == 409
    assert (await action(client, management, identifier, "recall", "Изменить веса")).status_code == 403
    management.login("teacher")
    assert (await action(client, management, identifier, "recall", "Изменить веса")).status_code == 403
    management.login("program_head", deny=("recall",))
    assert (await action(client, management, identifier, "recall", "Изменить веса")).status_code == 403
    management.login("program_head")
    assert (await action(client, management, identifier, "recall", "  ")).status_code == 400
    response = await action(client, management, identifier, "recall", "Изменить веса")
    assert response.status_code == 200, response.text
    draft = response.json()["revision_id"]
    current = (await client.get(management.path)).json()
    assert current["rules"] == before
    assert [r["status"] for r in current["revisions"]] == ["recalled", "draft"]
    assert (await action(client, management, draft, "apply")).status_code == 409
    assert (await action(client, management, draft, "submit")).status_code == 200
    assert (await action(client, management, draft, "approve")).status_code == 403
    management.login("department_staff", identifier=uuid4())
    assert (await action(client, management, draft, "approve")).status_code == 200
    assert (await action(client, management, draft, "apply")).status_code == 200


async def test_new_control_stays_empty_and_archive_keeps_grades(client, management):
    """Создать пустую работу и сохранить оценки архивной при явном применении формулы."""
    identifier, _ = await assign_edit(client, management)
    new_lesson = uuid4()
    async with management.sessions.begin() as session:
        session.add(
            Lesson(
                id=new_lesson,
                offering_id=management.offering.id,
                date=date.today(),
                pair_number=8,
                lesson_type="control",
                extra=True,
            )
        )
        old_count = await session.scalar(select(func.count()).select_from(Grade))
    data = (await client.get(management.path)).json()
    module = data["rules"]["events"][0]["module_id"]
    before = (await client.get(management.prepared.path)).json()["students"][0]["brs_points"]
    path = management.path + "/control-elements"
    response = await client.post(
        path, json={"name": "Новая работа", "lesson_id": str(new_lesson), "module_id": module, "weight": 50}
    )
    assert response.status_code == 201, response.text
    element = response.json()["element_id"]
    async with management.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Grade)) == old_count
    assert (await client.get(management.prepared.path)).json()["students"][0]["brs_points"] == before
    foreign = await client.post(
        path, json={"name": "Чужое занятие", "lesson_id": str(uuid4()), "module_id": module, "weight": 1}
    )
    assert foreign.status_code == 400
    assert (await client.patch(path + "/" + element, json={"name": "Контрольная"})).status_code == 200
    source_element = str(management.prepared.source.event_guids[0])
    assert (await client.patch(path + "/" + source_element, json={"weight": 51})).status_code == 200
    assert (await client.delete(path + "/" + source_element)).status_code == 200
    new_scale = await client.patch(
        f"/api/v1/grading-scales/{management.offering.grading_scale_id}",
        json={"name": "Шкала с новым названием", "values": [str(value) for value in range(11)]},
    )
    assert new_scale.status_code == 201, new_scale.text
    for scale_id in (
        str(management.offering.grading_scale_id),
        new_scale.json()["id"],
        new_scale.json()["id"],
    ):
        response = await client.post(management.path, json={"scale_id": scale_id})
        assert response.status_code == 200, response.text
        assert response.json()["revision_id"] == identifier
    draft = (await client.get(management.path)).json()["revisions"][-1]
    assert draft["scale_id"] == new_scale.json()["id"]
    assert draft["archived_controls"] == [source_element]
    assert draft["local_controls"][0]["id"] == element
    assert draft["weights"]["event_weights"] == {element: 50}
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    assert (await action(client, management, identifier, "apply")).status_code == 200
    async with management.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Grade)) == old_count
        event = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == "grading_scheme.applied")
        )
        assert event.data["revision_id"] == identifier
    current = (await client.get(management.path)).json()
    assert current["rules"]["archived_controls"] == [source_element]
    assert current["rules"]["local_controls"][0]["name"] == "Контрольная"
    (archived,) = (
        event for event in current["rules"]["events"] if event["source_event_guid"] == source_element
    )
    assert archived["weight"] == 51 and archived["weight_owner_id"] == f"local:{identifier}"
    assert (await client.get(management.prepared.path)).json()["students"][0]["brs_points"] != before

    management.login("teacher")
    student = management.prepared.world.students[0]
    added = await client.post(
        management.path.removesuffix("/grading-scheme") + "/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={
            "items": [
                {
                    "student_id": str(student),
                    "lesson_id": str(new_lesson),
                    "grade_type": "control",
                    "value": "4",
                }
            ]
        },
    )
    assert added.status_code == 200 and added.json()["applied"] == 1, added.text
    rated = (await client.get(management.prepared.path)).json()["students"][0]["brs_points"]
    source = management.prepared.source
    source.rows[EVENTS_SQL][0]["raw_weight"] = 250000
    async with management.sessions.begin() as session:
        await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            management.offering.id, source.guid, source.links
        )
    management.login("program_head")
    recalled = await action(client, management, identifier, "recall", "Новые параметры источника")
    assert recalled.status_code == 200, recalled.text
    draft_id = recalled.json()["revision_id"]
    management.login("teacher")
    rebased = await client.post(management.path, json={"scale_id": new_scale.json()["id"]})
    assert rebased.status_code == 200 and rebased.json()["revision_id"] == draft_id, rebased.text
    rebased_draft = (await client.get(management.path)).json()["revisions"][-1]
    assert rebased_draft["local_controls"][0]["id"] == element
    assert rebased_draft["archived_controls"] == [source_element]
    weights = draft["weights"]
    assert (await client.patch(management.path, json=weights)).status_code == 200
    assert (await action(client, management, draft_id, "submit")).status_code == 200
    management.login("department_staff", identifier=uuid4())
    assert (await action(client, management, draft_id, "approve")).status_code == 200
    assert (await action(client, management, draft_id, "apply")).status_code == 200
    management.login("teacher")
    assert (await client.get(management.prepared.path)).json()["students"][0]["brs_points"] == rated


async def _new_lesson(management):
    lesson = uuid4()
    async with management.sessions.begin() as session:
        session.add(
            Lesson(
                id=lesson,
                offering_id=management.offering.id,
                date=date.today(),
                pair_number=7,
                lesson_type="control",
                extra=True,
            )
        )
    return lesson


async def _approve_apply(client, management, identifier):
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    result = await action(client, management, identifier, "apply")
    assert result.status_code == 200, result.text


async def test_pending_control_rejects_only_unapplied_rows(client, management):
    """Сохранить сводку и действующие оценки до явного применения новой работы."""
    identifier, _ = await assign_edit(client, management)
    lesson = await _new_lesson(management)
    response = await client.post(
        management.path + "/control-elements",
        json={"lesson_id": str(lesson), "name": "Работа", "module_id": "10", "weight": 0},
    )
    assert response.status_code == 201, response.text
    path = management.path.removesuffix("/grading-scheme") + "/grades:bulk"
    item = {
        "student_id": str(management.prepared.world.students[0]),
        "lesson_id": str(lesson),
        "grade_type": "control",
        "value": "7",
    }
    existing = item | {"lesson_id": str(management.prepared.second_lesson), "grade_type": "current"}

    async def write(items):
        result = await client.post(path, headers={"Idempotency-Key": str(uuid4())}, json={"items": items})
        assert result.status_code == 200, result.text
        return result.json()

    async def blocked(mixed=False):
        result = await write([item, item | {"grade_type": "current"}] + ([existing] if mixed else []))
        assert result["applied"] == int(mixed)
        assert [(e["index"], e["code"]) for e in result["errors"]] == [
            (0, "grading_element_not_applied"),
            (1, "grading_element_not_applied"),
        ]
        assert (await client.get(management.prepared.path)).status_code == 200
        async with management.sessions() as session:
            assert await session.scalar(select(Grade.id).where(Grade.lesson_id == lesson)) is None

    await blocked(True)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    await blocked()
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    await blocked()
    management.login("admin")
    recalled = await action(client, management, identifier, "recall", "Уточнить")
    identifier = recalled.json()["revision_id"]
    await blocked()
    await _approve_apply(client, management, identifier)
    assert (await write([item]))["created"] == 1
    assert (await client.get(management.prepared.path)).status_code == 200


@pytest.mark.parametrize("change", ["move", "swap", "missing", "replace"])
@pytest.mark.parametrize("archived", [True, False])
async def test_rebase_preserves_lesson(client, management, change, archived):
    """Отклонить смену привязки GUID без изменения черновика и расчёта."""
    identifier, body = await assign_edit(client, management)
    source = management.prepared.source
    guid, load = source.event_guids
    first, second = source.links
    if archived:
        assert (await client.delete(management.path + f"/control-elements/{guid}")).status_code == 200
        body.update(event_weights={}, answer_weight=60)
        assert (await client.patch(management.path, json=body)).status_code == 200
    await _approve_apply(client, management, identifier)
    links = {second: load}
    if change == "move":
        links[await _new_lesson(management)] = guid
    elif change == "swap":
        links = {first: load, second: guid}
    elif change == "replace":
        links[first] = uuid4()
        source.rows[EVENTS_SQL][0]["event_guid"] = str(links[first])
    before = (await client.get(management.prepared.path)).json()["students"]
    async with management.sessions.begin() as session:
        await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            management.offering.id, source.guid, links
        )
    management.login("admin")
    assert (await action(client, management, identifier, "recall", "Изменение основы")).status_code == 200
    draft = (await client.get(management.path)).json()
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == 409 and response.json()["code"] == "grading_source_changed"
    assert (await client.get(management.path)).json() == draft
    assert (await client.get(management.prepared.path)).json()["students"] == before


@pytest.mark.parametrize("remove", ["delete", "unlink"])
async def test_edit_after_removal_requires_new_assignment(client, management, remove):
    """Сохранить отдельное полномочие назначения после удаления или отвязки черновика."""
    async with management.sessions.begin() as session:
        await session.execute(delete(Grade))
        await session.execute(delete(Attendance))
    identifier, body = await assign_edit(client, management)
    if remove == "delete":
        assert (await action(client, management, identifier, "submit")).status_code == 200
        assert (await action(client, management, identifier, "recall", "Уточнить")).status_code == 200
        result = await client.delete(management.path)
    else:
        result = await client.post(management.path + "/unlink")
    assert result.status_code == 204
    response = await client.patch(management.path, json=body)
    assert response.status_code == 409 and response.json()["code"] == "grading_scheme_unassigned"
    management.login("admin", deny=("assign",))
    denied = await client.post(management.path, json={"scale_id": str(management.offering.grading_scale_id)})
    assert denied.status_code == 403
    management.login("admin")
    identifier, _ = await assign_edit(client, management)
    await _approve_apply(client, management, identifier)


@pytest.mark.parametrize("prepared", [AVERAGE_SCRIPT], indirect=True)
async def test_average_rebased_controls_visible_only_to_managers(client, management):
    """Получить идентификатор новой работы из редакции до её применения."""
    scale = {"scale_id": str(management.offering.grading_scale_id)}
    identifier = (await client.post(management.path, json=scale)).json()["revision_id"]
    await _approve_apply(client, management, identifier)
    source = management.prepared.source
    guid, lesson = uuid4(), await _new_lesson(management)
    source.rows[EVENTS_SQL].append(source.rows[EVENTS_SQL][0] | {"event_id": "12", "event_guid": str(guid)})
    async with management.sessions.begin() as session:
        await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            management.offering.id, source.guid, source.links | {lesson: guid}
        )
    management.login("admin")
    assert (await action(client, management, identifier, "recall", "Обновить состав")).status_code == 200
    assert (await client.post(management.path, json=scale)).status_code == 200
    management.login("teacher")
    scheme = (await client.get(management.path)).json()
    draft = scheme["revisions"][-1]
    assert draft["weights"] is None and all(
        e["source_event_guid"] != str(guid) for e in scheme["rules"]["events"]
    )
    element = next(e for e in draft["source_controls"] if e["lesson_id"] == str(lesson))
    assert element["source_event_guid"] == str(guid)
    path = management.path + "/control-elements/" + element["source_event_guid"]
    assert (await client.patch(path, json={"name": "Уточнённое название"})).status_code == 200
    assert (await client.delete(path)).status_code == 200
    management.login("program_head")
    revision = (await client.get(management.path)).json()["revisions"][-1]
    assert revision["source_controls"] == draft["source_controls"]
    assert revision["control_labels"][str(guid)] == "Уточнённое название"
    assert revision["archived_controls"] == [str(guid)]
    management.login("student")
    personal = (await client.get(management.path)).json()
    assert len(personal["revisions"]) == 1
    assert personal["revisions"][0]["source_controls"] == []
    assert str(guid) not in str(personal)


async def test_rebase_cannot_reuse_lesson_still_in_effect(client, management):
    """Не подменить ещё действующую работу после её удаления из новой основы."""
    source = management.prepared.source
    first, second = source.links
    async with management.sessions.begin() as session:
        await session.execute(delete(Grade).where(Grade.lesson_id == first))
    identifier, body = await assign_edit(client, management)
    await _approve_apply(client, management, identifier)
    source.rows[EVENTS_SQL].pop(0)
    async with management.sessions.begin() as session:
        await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            management.offering.id, source.guid, {second: source.event_guids[1]}
        )
    management.login("admin")
    assert (await action(client, management, identifier, "recall", "Обновить основу")).status_code == 200
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == 200, response.text
    identifier = response.json()["revision_id"]
    create = await client.post(
        management.path + "/control-elements",
        json={"lesson_id": str(first), "name": "Другая работа", "module_id": "10", "weight": 50},
    )
    assert create.status_code == 409 and create.json()["code"] == "control_lesson_in_use"
    body.update(event_weights={}, answer_weight=60)
    assert (await client.patch(management.path, json=body)).status_code == 200
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    item = {
        "student_id": str(management.prepared.world.students[0]),
        "lesson_id": str(first),
        "grade_type": "control",
        "value": "7",
    }
    added = await client.post(
        management.path.removesuffix("/grading-scheme") + "/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={"items": [item]},
    )
    assert added.json()["created"] == 1
    response = await action(client, management, identifier, "apply")
    assert response.status_code == 409 and response.json()["code"] == "grading_data_incompatible"
    assert (await client.get(management.prepared.path)).status_code == 200
