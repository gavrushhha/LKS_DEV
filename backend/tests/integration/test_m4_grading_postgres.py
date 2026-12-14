"""Согласованные области руководителей, отзыв и работа с контрольными элементами."""

import pytest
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
