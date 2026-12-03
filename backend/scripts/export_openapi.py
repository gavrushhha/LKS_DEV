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
DICTIONARY_ROUTES = frozenset(
    {
        "/api/v1/dictionaries/groups",
        "/api/v1/dictionaries/disciplines",
        "/api/v1/dictionaries/teachers",
        "/api/v1/dictionaries/rooms",
        "/api/v1/dictionaries/grading-scales",
    }
)
SCHEDULE_ROUTES = frozenset(
    {
        "/api/v1/schedule",
        "/api/v1/schedule/entries/{entry_id}",
        "/api/v1/schedule/rooms/{room_id}/occupancy",
        "/api/v1/schedule/bell-schedules",
    }
)
IMPLEMENTED_ROUTES = DICTIONARY_ROUTES | SCHEDULE_ROUTES | frozenset({"/health", "/ready"})
CREATE_LESSON_ROUTE = "/api/v1/journal/offerings/{offering_id}/lessons"
PATCH_LESSON_ROUTE = "/api/v1/journal/lessons/{lesson_id}"
_HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
_PARAM_CONSTRAINTS = ("type", "maxLength", "minLength", "minimum", "maximum", "default", "pattern", "enum")


def _unwrap_nullable(schema: dict[str, Any]) -> dict[str, Any]:
    if "anyOf" in schema:
        non_null = [option for option in schema["anyOf"] if option.get("type") != "null"]
        if len(non_null) == 1:
            merged = dict(non_null[0])
            for key in ("default", "description"):
                if key in schema and key not in merged:
                    merged[key] = schema[key]
            return merged
    return schema


def _resolve_schema(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    resolved = _unwrap_nullable(schema)
    if "$ref" in resolved:
        resolved = components[resolved["$ref"].rsplit("/", 1)[-1]]
    return resolved


def _verify_parameters(
    spec_name: str,
    route: str,
    act_params: list[dict[str, Any]],
    exp_params: list[dict[str, Any]],
) -> None:
    act_by_key = {(item["name"], item["in"]): item for item in act_params}
    exp_by_key = {(item["name"], item["in"]): item for item in exp_params}
    if set(act_by_key) != set(exp_by_key):
        raise ValueError(f"{spec_name}: набор параметров не совпадает для {route}")
    for key, exp_param in exp_by_key.items():
        act_param = act_by_key[key]
        if bool(act_param.get("required", False)) != bool(exp_param.get("required", False)):
            raise ValueError(f"{spec_name}: обязательность параметра {key[0]} не совпадает для {route}")
        act_schema = _unwrap_nullable(act_param.get("schema", {}))
        exp_schema = _unwrap_nullable(exp_param.get("schema", {}))
        for constraint in _PARAM_CONSTRAINTS:
            if constraint in exp_schema and act_schema.get(constraint) != exp_schema[constraint]:
                raise ValueError(
                    f"{spec_name}: ограничение {constraint} параметра {key[0]} не совпадает для {route}"
                )


def _verify_response_schema(
    spec_name: str,
    route: str,
    act_schema: dict[str, Any],
    exp_schema: dict[str, Any],
    act_components: dict[str, Any],
) -> None:
    if "$ref" in exp_schema:
        if act_schema.get("$ref") != exp_schema["$ref"]:
            raise ValueError(f"{spec_name}: схема ответа 200 не совпадает для {route}")
        return
    if "anyOf" in exp_schema:
        if act_schema.get("anyOf") != exp_schema["anyOf"]:
            raise ValueError(f"{spec_name}: варианты ответа 200 не совпадают для {route}")
        return
    resolved = _resolve_schema(act_schema, act_components)
    if resolved.get("type") != exp_schema.get("type"):
        raise ValueError(f"{spec_name}: тип ответа 200 не совпадает для {route}")
    if "items" in exp_schema:
        act_items = resolved.get("items", {})
        if act_items.get("$ref") != exp_schema["items"].get("$ref"):
            raise ValueError(f"{spec_name}: $ref элементов 200 не совпадает для {route}")
    if "properties" in exp_schema:
        if set(resolved.get("properties", {})) != set(exp_schema["properties"]):
            raise ValueError(f"{spec_name}: поля ответа 200 не совпадают для {route}")


def verify_openapi_contract(actual: dict[str, Any]) -> None:
    """Сверить две эталонные спеки между собой и сгенерированную схему OpenAPI с ними."""
    spec_bytes = [path.read_bytes() for path in REFERENCE_SPECS]
    if spec_bytes[0] != spec_bytes[1]:
        raise ValueError("Эталонные OpenAPI-спеки в backend/openapi и docs/ различаются")

    act_components = actual.get("components", {}).get("schemas", {})
    for spec_path, raw_bytes in zip(REFERENCE_SPECS, spec_bytes, strict=True):
        expected = cast(dict[str, Any], yaml.safe_load(raw_bytes.decode("utf-8")))
        actual_paths = actual.get("paths", {})
        missing = {route for route in IMPLEMENTED_ROUTES if "get" not in actual_paths.get(route, {})}
        if missing:
            raise ValueError(f"{spec_path.name}: отсутствуют маршруты: {', '.join(sorted(missing))}")
        expected_create = expected["paths"][CREATE_LESSON_ROUTE]["post"]["responses"]
        actual_create = actual_paths.get(CREATE_LESSON_ROUTE, {}).get("post", {}).get("responses", {})
        if not expected_create.keys() <= actual_create.keys():
            raise ValueError(f"{spec_path.name}: отсутствуют ответы POST для {CREATE_LESSON_ROUTE}")
        for route, act_path_item in actual_paths.items():
            if route not in expected.get("paths", {}):
                raise ValueError(f"{spec_path.name}: маршрут {route} отсутствует в эталонной спеке")
            exp_path_item = expected["paths"][route]
            for method, act_op in act_path_item.items():
                if method not in _HTTP_METHODS:
                    continue
                if method not in exp_path_item:
                    raise ValueError(f"{spec_path.name}: метод {method} для {route} отсутствует в спеке")
                response_422 = act_op.get("responses", {}).get("422")
                if response_422 is not None and (
                    (
                        "422" not in exp_path_item[method]["responses"]
                        and (route, method) != (PATCH_LESSON_ROUTE, "patch")
                    )
                    or set(response_422.get("content", {})) != {"application/problem+json"}
                ):
                    raise ValueError(f"{spec_path.name}: некорректный 422 в {route}")
                if route not in IMPLEMENTED_ROUTES:
                    continue
                exp_op = exp_path_item[method]
                if route in DICTIONARY_ROUTES or route in SCHEDULE_ROUTES:
                    if act_op.get("operationId") != exp_op.get("operationId"):
                        raise ValueError(f"{spec_path.name}: operationId не совпадает для {route}")
                    if {"bearerAuth": []} not in act_op.get("security", []):
                        raise ValueError(f"{spec_path.name}: отсутствует bearerAuth в {route}")
                if set(act_op["responses"]) != set(exp_op["responses"]):
                    raise ValueError(f"{spec_path.name}: коды ответов не совпадают для {route}")
                act_headers = set(act_op["responses"]["200"].get("headers", {}))
                exp_headers = set(exp_op["responses"]["200"].get("headers", {}))
                if act_headers != exp_headers:
                    raise ValueError(f"{spec_path.name}: заголовки 200 не совпадают для {route}")
                _verify_parameters(
                    spec_path.name,
                    route,
                    act_op.get("parameters", []),
                    exp_op.get("parameters", []),
                )
                act_schema = act_op["responses"]["200"]["content"]["application/json"]["schema"]
                exp_schema = exp_op["responses"]["200"]["content"]["application/json"]["schema"]
                _verify_response_schema(spec_path.name, route, act_schema, exp_schema, act_components)

        exp_components = expected["components"]["schemas"]
        for schema_name in (
            "ScheduleList",
            "ScheduleDay",
            "ScheduleByDay",
            "ScheduleEntry",
            "SourceInfo",
            "PageMeta",
            "Ref",
            "BellPair",
            "BellSchedule",
        ):
            if act_components[schema_name] != exp_components[schema_name]:
                raise ValueError(f"{spec_path.name}: схема {schema_name} не соответствует контракту")
        for schema_name in ("Problem", "DictionaryItem", "GradingScale"):
            exp_sch = exp_components[schema_name]
            act_sch = act_components[schema_name]
            if set(act_sch.get("required", ())) != set(exp_sch.get("required", ())):
                raise ValueError(f"{spec_path.name}: required не совпадает у {schema_name}")
            if set(act_sch["properties"]) != set(exp_sch["properties"]):
                raise ValueError(f"{spec_path.name}: properties не совпадают у {schema_name}")

        exp_brs = exp_components["GradingScale"]["properties"]["brs_thresholds"]["anyOf"][0]["items"]
        act_brs = act_components["BrsThreshold"]
        if set(act_brs.get("required", ())) != set(exp_brs.get("required", ())):
            raise ValueError(f"{spec_path.name}: required не совпадает у BrsThreshold")
        if set(act_brs["properties"]) != set(exp_brs["properties"]):
            raise ValueError(f"{spec_path.name}: properties не совпадают у BrsThreshold")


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
