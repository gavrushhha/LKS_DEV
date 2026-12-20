"""Проверки серверных назначений согласующих без внешних сервисов."""

import json
from uuid import uuid4

import pytest

from app.core.errors import ApiError
from app.integrations.doc_assignees import FileDocAssignees


async def test_direct_route_does_not_require_bindings_file():
    """Разрешить маршрут по UUID без файла ролевых назначений."""
    assert await FileDocAssignees("").resolve(uuid4(), set()) == {}


@pytest.mark.parametrize(
    "content", ["{", '{"owners":{}}', '{"owners":{"invalid":{}}}', '{"owners":{},"extra":true}']
)
async def test_invalid_or_missing_owner_is_unavailable(tmp_path, content):
    """Отказать при повреждённой карте и отсутствии назначений владельца."""
    path = tmp_path / "bindings.json"
    path.write_text(content)
    with pytest.raises(ApiError) as error:
        await FileDocAssignees(str(path)).resolve(uuid4(), {"methodist"})
    assert error.value.status_code == 503


async def test_resolve_all_roles_for_exact_owner_from_one_file(tmp_path):
    """Не смешивать сотрудников разных владельцев и вернуть все нужные назначения."""
    owner, other, first, second = uuid4(), uuid4(), uuid4(), uuid4()
    path = tmp_path / "bindings.json"
    path.write_text(
        json.dumps(
            {
                "owners": {
                    str(owner): {"methodist": [str(first)], "admin": [str(second)]},
                    str(other): {"methodist": [str(second)]},
                }
            }
        ),
        encoding="utf-8-sig",
    )
    actual = await FileDocAssignees(str(path)).resolve(owner, {"methodist", "admin"})
    assert actual == {"methodist": first, "admin": second}


@pytest.mark.parametrize("count", [0, 2])
async def test_empty_and_ambiguous_role_is_unavailable(tmp_path, count):
    """Не выбирать произвольного сотрудника при отсутствии однозначного назначения."""
    owner = uuid4()
    path = tmp_path / "bindings.json"
    path.write_text(json.dumps({"owners": {str(owner): {"methodist": [str(uuid4()) for _ in range(count)]}}}))
    with pytest.raises(ApiError) as error:
        await FileDocAssignees(str(path)).resolve(owner, {"methodist"})
    assert error.value.status_code == 503


@pytest.mark.parametrize("duplicate", ["role", "owner", "owner_case"])
async def test_duplicate_json_keys_are_rejected(tmp_path, duplicate):
    """Не принять последнее из нескольких конфликтующих серверных назначений."""
    owner, first, second = uuid4(), uuid4(), uuid4()
    if duplicate == "role":
        text = f'{{"owners":{{"{owner}":{{"methodist":["{first}"],"methodist":["{second}"]}}}}}}'
    else:
        alternate = str(owner).upper() if duplicate == "owner_case" else str(owner)
        text = (
            f'{{"owners":{{"{owner}":{{"methodist":["{first}"]}},'
            f'"{alternate}":{{"methodist":["{second}"]}}}}}}'
        )
    path = tmp_path / "bindings.json"
    path.write_text(text)
    with pytest.raises(ApiError) as error:
        await FileDocAssignees(str(path)).resolve(owner, {"methodist"})
    assert error.value.status_code == 503
