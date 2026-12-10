"""Проверка контракта создания локального шаблона шкалы."""

import yaml

from app.main import app
from scripts.export_openapi import REFERENCE_SPECS, verify_openapi_contract


def test_local_scale_create_contract() -> None:
    """Сверить маршрут, поля и ответы с обеими эталонными спецификациями."""
    actual = app.openapi()
    verify_openapi_contract(actual)
    path = "/api/v1/grading-scales"
    operation = actual["paths"][path]["post"]
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    schema = actual["components"]["schemas"][body["$ref"].rsplit("/", 1)[-1]]
    for spec_path in REFERENCE_SPECS:
        expected = yaml.safe_load(spec_path.read_text(encoding="utf-8"))["paths"][path]["post"]
        expected_schema = expected["requestBody"]["content"]["application/json"]["schema"]
        assert operation["operationId"] == expected["operationId"]
        assert set(operation["responses"]) == set(expected["responses"])
        assert set(schema["required"]) == set(expected_schema["required"])
        assert set(schema["properties"]) == set(expected_schema["properties"])
        assert schema["additionalProperties"] is False
