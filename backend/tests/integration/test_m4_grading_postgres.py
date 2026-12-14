"""Согласованные области руководителей, отзыв и работа с контрольными элементами."""

from uuid import uuid4

import pytest
from test_grading_management_postgres import action, assign_edit
from test_grading_management_postgres import management as management
from test_grading_management_postgres import prepared as prepared
from test_grading_management_postgres import world as world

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
