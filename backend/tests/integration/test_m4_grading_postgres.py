"""Согласованные области руководителей, отзыв и работа с контрольными элементами."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_grading_management_postgres import action, assign_edit
from test_grading_management_postgres import management as management
from test_grading_management_postgres import prepared as prepared
from test_grading_management_postgres import world as world

from app.models.journal import Grade, Lesson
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
