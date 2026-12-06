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
