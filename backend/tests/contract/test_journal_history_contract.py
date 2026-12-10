"""Контроль контракта фильтров, ролей и ответа истории в CI."""

from copy import deepcopy

import pytest

from app.main import app
from scripts.export_openapi import HISTORY_ROUTE, verify_openapi_contract

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("change", ["operation", "parameter", "status", "cursor", "action"])
def test_history_contract_detects_drift(change):
    """Обнаружить несовместимый маршрут, фильтр, ошибку, курсор или действие."""
    schema = deepcopy(app.openapi())
    operation = schema["paths"][HISTORY_ROUTE]["get"]
    if change == "operation":
        operation["operationId"] = "wrongHistory"
    elif change == "parameter":
        operation["parameters"] = [p for p in operation["parameters"] if p["name"] != "student_id"]
    elif change == "status":
        del operation["responses"]["503"]
    elif change == "cursor":
        operation["responses"]["200"]["headers"] = {}
    else:
        schema["components"]["schemas"]["AuditRecord"]["properties"]["action"]["enum"] = ["created"]
    with pytest.raises(ValueError, match="history"):
        verify_openapi_contract(schema)
