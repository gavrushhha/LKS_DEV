"""Контроль идентификаторов и ответов API оценок в экспорте CI."""

from copy import deepcopy

import pytest

from app.main import app
from scripts.export_openapi import verify_openapi_contract


@pytest.mark.parametrize("change", ["operationId", "status", "problem"])
def test_detect_grade_contract_drift(change):
    schema = deepcopy(app.openapi())
    operation = schema["paths"]["/api/v1/journal/offerings/{offering_id}/grades:bulk"]["post"]
    if change == "operationId":
        operation["operationId"] = "wrongOperation"
    elif change == "status":
        del operation["responses"]["409"]
    else:
        operation["responses"]["409"]["content"] = {}
    with pytest.raises(ValueError, match="grades:bulk"):
        verify_openapi_contract(schema)


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/journal/offerings/{offering_id}/grades:bulk", "post"),
        ("/api/v1/journal/grades/{grade_id}", "patch"),
    ],
)
def test_reject_wrong_grade_request_body(path, method):
    schema = deepcopy(app.openapi())
    schema["paths"][path][method]["requestBody"]["content"]["application/json"]["schema"] = {
        "type": "boolean"
    }
    with pytest.raises(ValueError, match="схема тела запроса"):
        verify_openapi_contract(schema)


@pytest.mark.parametrize(
    ("field", "changes"),
    [
        ("weight", {"type": "string"}),
        ("weight", {"default": "1.0"}),
        ("weight", {"default": True}),
        ("comment", {"nullable": True}),
    ],
)
def test_reject_bulk_item_schema_drift(field, changes):
    schema = deepcopy(app.openapi())
    components = schema["components"]["schemas"]
    item = components["GradeBulkRequest"]["properties"]["items"]["items"]
    if "$ref" in item:
        item = components[item["$ref"].rsplit("/", 1)[-1]]
    item["properties"][field].update(changes)
    with pytest.raises(ValueError, match="схема тела запроса"):
        verify_openapi_contract(schema)


def test_reject_required_patch_comment():
    schema = deepcopy(app.openapi())
    schema["components"]["schemas"]["GradePatchRequest"]["required"].append("comment")
    with pytest.raises(ValueError, match="схема тела запроса"):
        verify_openapi_contract(schema)
