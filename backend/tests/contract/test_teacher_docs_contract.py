"""Проверки защиты контракта документов от расхождений с OpenAPI."""

from copy import deepcopy

import pytest

from app.main import app
from scripts.export_openapi import verify_openapi_contract


@pytest.mark.parametrize("change", ["route", "schema"])
def test_teacher_documents_contract_detects_drift(change):
    """Отклонить расхождение маршрута или разрешённых полей создания документа."""
    actual = deepcopy(app.openapi())
    if change == "route":
        actual["paths"]["/api/v1/teacher-docs"]["post"]["responses"]["201"]["description"] = "Изменено"
    else:
        actual["components"]["schemas"]["DocCreate"]["properties"]["owner_teacher_id"] = {"type": "string"}
    with pytest.raises(ValueError, match="документов преподавателя"):
        verify_openapi_contract(actual)
