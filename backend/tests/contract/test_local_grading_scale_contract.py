"""Проверка контракта создания локального шаблона шкалы."""

import pytest
import yaml
from jsonschema import Draft202012Validator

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
        fields = schema["properties"]
        expected_fields = expected_schema["properties"]
        assert fields["name"]["pattern"] == expected_fields["name"]["pattern"]
        assert fields["values"]["items"]["pattern"] == expected_fields["values"]["items"]["pattern"]
        assert fields["pass_value"]["anyOf"][0]["pattern"] == expected_fields["pass_value"]["pattern"]
        assert (
            actual["components"]["schemas"]["BrsThreshold"]["properties"]["grade"]["pattern"]
            == expected_fields["brs_thresholds"]["anyOf"][0]["items"]["properties"]["grade"]["pattern"]
        )


@pytest.mark.parametrize(
    ("payload", "valid"),
    [
        ({"name": "Шка\x00ла", "values": ["3"]}, False),
        ({"name": "Шкала", "values": ["\x00"]}, False),
        ({"name": "Шкала", "values": ["\x00"], "pass_value": "\x00"}, False),
        (
            {"name": "Шкала", "values": ["\x00"], "brs_thresholds": [{"min_points": 0, "grade": "\x00"}]},
            False,
        ),
        (
            {
                "name": "Шкала 中文 🎓",
                "values": ["Зачёт ✅"],
                "pass_value": "Зачёт ✅",
                "brs_thresholds": [{"min_points": 0, "grade": "Зачёт ✅"}],
            },
            True,
        ),
    ],
)
def test_scale_string_contract(payload: dict, valid: bool) -> None:
    """Согласовать допустимые строки входа и ответа в runtime и обеих спецификациях."""
    actual = app.openapi()["components"]["schemas"]
    saved = payload | {"id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee"}
    cases = [(actual["GradingScaleCreate"], payload), (actual["GradingScale"], saved)]
    for spec_path in REFERENCE_SPECS:
        expected = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        cases.extend(
            [
                (
                    expected["paths"]["/api/v1/grading-scales"]["post"]["requestBody"]["content"][
                        "application/json"
                    ]["schema"],
                    payload,
                ),
                (expected["components"]["schemas"]["GradingScale"], saved),
            ]
        )
    for schema, data in cases:
        validator = Draft202012Validator({"components": {"schemas": actual}, **schema})
        assert validator.is_valid(data) is valid
