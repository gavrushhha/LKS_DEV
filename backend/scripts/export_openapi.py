"""Экспорт сгенерированной OpenAPI-схемы и сверка с эталонными контрактами (CI)."""

import argparse
import json
from pathlib import Path
from typing import Any, cast

import yaml  # type: ignore[import-untyped]

from app.main import app

BACKEND = Path(__file__).resolve().parents[1]
REFERENCE_SPECS = (
    BACKEND / "openapi" / "openapi.yaml",
    BACKEND.parent / "docs" / "ЛКС_этап1_расписание_журнал.openapi.yaml",
)
DICTIONARY_ROUTES = (
    "/api/v1/dictionaries/groups",
    "/api/v1/dictionaries/disciplines",
    "/api/v1/dictionaries/teachers",
    "/api/v1/dictionaries/rooms",
    "/api/v1/dictionaries/grading-scales",
)


def verify_openapi_contract(actual: dict[str, Any]) -> None:
    """Сверить сгенерированную схему OpenAPI с эталонными YAML-спецификациями."""
    for spec_path in REFERENCE_SPECS:
        expected = cast(dict[str, Any], yaml.safe_load(spec_path.read_text(encoding="utf-8")))
        for route in DICTIONARY_ROUTES:
            exp_op = expected["paths"][route]["get"]
            act_op = actual["paths"][route]["get"]
            if act_op["operationId"] != exp_op["operationId"]:
                raise ValueError(f"{spec_path.name}: operationId не совпадает для {route}")
            if set(act_op["responses"]) != set(exp_op["responses"]):
                raise ValueError(f"{spec_path.name}: коды ответов не совпадают для {route}")
            if "422" in act_op["responses"]:
                raise ValueError(f"{spec_path.name}: лишний 422 в {route}")
            act_headers = set(act_op["responses"]["200"].get("headers", {}))
            exp_headers = set(exp_op["responses"]["200"].get("headers", {}))
            if act_headers != exp_headers:
                raise ValueError(f"{spec_path.name}: заголовки 200 не совпадают для {route}")
            act_schema = act_op["responses"]["200"]["content"]["application/json"]["schema"]
            exp_schema = exp_op["responses"]["200"]["content"]["application/json"]["schema"]
            if act_schema.get("type") != exp_schema.get("type") or (
                act_schema.get("items", {}).get("$ref") != exp_schema.get("items", {}).get("$ref")
            ):
                raise ValueError(f"{spec_path.name}: схема ответа 200 не совпадает для {route}")

        for schema_name in ("Problem", "DictionaryItem", "GradingScale"):
            exp_sch = expected["components"]["schemas"][schema_name]
            act_sch = actual["components"]["schemas"][schema_name]
            if not set(exp_sch.get("required", ())).issubset(act_sch.get("required", ())):
                raise ValueError(f"{spec_path.name}: не совпадают required у {schema_name}")
            if not set(exp_sch["properties"]).issubset(act_sch["properties"]):
                raise ValueError(f"{spec_path.name}: отсутствуют поля у {schema_name}")


def main() -> None:
    """Экспортировать generated.json и при флаге --check проверить соответствие контрактам."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Проверить соответствие эталонным YAML-спекам")
    args = parser.parse_args()

    schema = app.openapi()
    out = BACKEND / "openapi" / "generated.json"
    out.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"written: {out}")
    if args.check:
        verify_openapi_contract(schema)
        print("openapi contract check: OK")


if __name__ == "__main__":
    main()
