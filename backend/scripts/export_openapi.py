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
    BACKEND.parent / "docs" / "api" / "ЛКС_этап1_расписание_журнал.openapi.yaml",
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
HISTORY_ROUTE = "/api/v1/journal/offerings/{offering_id}/history"
GRADEBOOK_ROUTES = (
    "/api/v1/gradebook/{student_id}/assessments/{assessment_id}/retakes",
    "/api/v1/gradebook/{student_id}/semesters",
    "/api/v1/gradebook/{student_id}/semesters/{semester}",
    "/api/v1/gradebook/{student_id}/semesters/{semester}/disciplines/{discipline_id}",
    "/api/v1/gradebook/{student_id}/progress",
    "/api/v1/gradebook/{student_id}/progress/offerings/{offering_id}",
)
GRADE_OPERATIONS = {
    ("/api/v1/journal/offerings/{offering_id}/grades", "get"),
    ("/api/v1/journal/offerings/{offering_id}/grades:bulk", "post"),
    ("/api/v1/journal/grades/{grade_id}", "patch"),
    ("/api/v1/journal/grades/{grade_id}", "delete"),
}
JOURNAL_EXTRA_STATUSES = {
    (HISTORY_ROUTE, "get"): set(),
    **{operation: {"400"} for operation in GRADE_OPERATIONS},
    ("/api/v1/journal/offerings/{offering_id}/attendance:bulk", "post"): {
        "400",
        "401",
        "403",
        "404",
        "409",
        "422",
        "503",
    },
    ("/api/v1/journal/offerings", "get"): {"400", "401", "403", "503"},
    (CREATE_LESSON_ROUTE, "get"): {"400", "401", "503"},
    (CREATE_LESSON_ROUTE, "post"): {"400", "401", "403", "404", "503"},
    (PATCH_LESSON_ROUTE, "patch"): {"400", "401", "404", "422", "503"},
}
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


def _journal_schema(
    schema: dict[str, Any], components: dict[str, Any], *, request: bool, compare_defaults: bool = True
) -> dict[str, Any]:
    """Сравнить структуру и ограничения схем T7 без оформительских полей."""
    ref = schema.get("$ref")
    if ref:
        schema = components[ref.rsplit("/", 1)[-1]]
    result = {
        key: value
        for key, value in schema.items()
        if key in (*_PARAM_CONSTRAINTS, "format", "maxItems", "minItems")
    }
    if not compare_defaults:
        result.pop("default", None)
    elif isinstance(result.get("default"), bool):
        # В Python True == 1, но в JSON boolean и number — разные типы.
        result["default"] = ("boolean", result["default"])
    if "properties" in schema:
        result["properties"] = {
            key: _journal_schema(value, components, request=request, compare_defaults=compare_defaults)
            for key, value in schema["properties"].items()
            # В T7.1 БД ЛКС не хранит количество часов.
            if not (ref == "#/components/schemas/Offering" and key == "hours_total")
        }
    if "items" in schema:
        result["items"] = _journal_schema(
            schema["items"], components, request=request, compare_defaults=compare_defaults
        )
    if request and schema.get("required"):
        result["required"] = sorted(schema["required"])
    if schema.get("nullable"):
        # Эталон T7 пока описывает null в синтаксисе OpenAPI 3.0.
        return {"anyOf": [result, {"type": "null"}]}
    if "anyOf" in schema:
        result["anyOf"] = [
            _journal_schema(option, components, request=request, compare_defaults=compare_defaults)
            for option in schema["anyOf"]
        ]
    return result


def _verify_journal_contract(expected: dict[str, Any], actual: dict[str, Any]) -> None:
    reference = expected["components"]
    generated = actual.get("components", {})
    problem = {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}
    for (route, method), extra_statuses in JOURNAL_EXTRA_STATUSES.items():
        label = f"{method.upper()} {route}"
        ref_path = expected["paths"][route]
        ref_op = ref_path[method]
        act_op = actual.get("paths", {}).get(route, {}).get(method)
        if act_op is None:
            raise ValueError(f"{label}: операция отсутствует")
        if act_op.get("operationId") != ref_op["operationId"] or act_op.get("security") != [
            {"bearerAuth": []}
        ]:
            raise ValueError(f"{label}: operationId или авторизация не соответствует контракту")
        ref_params = [
            reference["parameters"][item["$ref"].rsplit("/", 1)[-1]] if "$ref" in item else item
            for item in ref_path.get("parameters", []) + ref_op.get("parameters", [])
        ]
        act_params = act_op.get("parameters", [])
        _verify_parameters("OpenAPI", label, act_params, ref_params)
        for param in act_params:
            ref_param = next(p for p in ref_params if (p["name"], p["in"]) == (param["name"], param["in"]))
            if _unwrap_nullable(param["schema"]).get("format") != ref_param["schema"].get("format"):
                raise ValueError(f"{label}: формат параметра {param['name']} не совпадает")

        ref_body = ref_op.get("requestBody")
        act_body = act_op.get("requestBody")
        if ref_body or act_body:
            if not ref_body or not act_body or ref_body.get("required") != act_body.get("required"):
                raise ValueError(f"{label}: обязательность тела запроса не совпадает")
            act_schema = act_body["content"].get("application/json", {}).get("schema", {})
            ref_schema = ref_body["content"]["application/json"]["schema"]
            if _journal_schema(act_schema, generated["schemas"], request=True) != _journal_schema(
                ref_schema, reference["schemas"], request=True
            ):
                raise ValueError(f"{label}: схема тела запроса не совпадает")

        responses = act_op.get("responses", {})
        if set(responses) != set(ref_op["responses"]) | extra_statuses:
            raise ValueError(f"{label}: статусы ответов не совпадают")
        success = next(status for status in ref_op["responses"] if status.startswith("2"))
        if success == "204":
            if responses[success].get("content"):
                raise ValueError(f"{label}: ответ 204 должен быть без тела")
        else:
            ref_schema = ref_op["responses"][success]["content"]["application/json"]["schema"]
            act_schema = responses[success]["content"].get("application/json", {}).get("schema", {})
            compare_defaults = (route, method) not in GRADE_OPERATIONS
            if _journal_schema(
                act_schema, generated["schemas"], request=False, compare_defaults=compare_defaults
            ) != _journal_schema(
                ref_schema, reference["schemas"], request=False, compare_defaults=compare_defaults
            ):
                raise ValueError(f"{label}: схема ответа {success} не совпадает")
        for status, response in responses.items():
            if status != success and response.get("content") != problem:
                raise ValueError(f"{label}: схема ошибки {status} не совпадает")
        if method == "patch":
            etag = {"schema": {"type": "string"}}
            if any(responses[status].get("headers", {}).get("ETag") != etag for status in ("200", "412")):
                raise ValueError(f"{label}: ответы 200 и 412 должны содержать ETag")
        if route == HISTORY_ROUTE and responses["200"].get("headers") != ref_op["responses"]["200"].get(
            "headers"
        ):
            raise ValueError(f"{label}: заголовок курсора не соответствует контракту")


def _verify_scoped_reads(expected: dict[str, Any], actual: dict[str, Any]) -> None:
    for route in (
        "/api/v1/grading-scales",
        "/api/v1/journal/offerings/{offering_id}/summary",
        *GRADEBOOK_ROUTES,
    ):
        reference = expected["paths"][route]
        expected_operation = reference["get"]
        operation = actual["paths"].get(route, {}).get("get", {})
        if operation.get("operationId") != expected_operation["operationId"] or operation.get("security") != [
            {"bearerAuth": []}
        ]:
            raise ValueError(f"{route}: operationId или авторизация не соответствует контракту")
        parameters = [
            expected["components"]["parameters"][item["$ref"].rsplit("/", 1)[-1]] if "$ref" in item else item
            for item in reference.get("parameters", []) + expected_operation.get("parameters", [])
        ]
        _verify_parameters("OpenAPI", route, operation.get("parameters", []), parameters)
        if operation["responses"] != expected_operation["responses"]:
            raise ValueError(f"{route}: ответы не соответствуют контракту")
    for name in ("StudentSummary", "JournalSummary"):
        generated = _journal_schema(
            actual["components"]["schemas"][name], actual["components"]["schemas"], request=False
        )
        reference_schema = expected["components"]["schemas"][name]
        # Общая GradingScale уже проверяется ниже; здесь сверяем саму проекцию.
        if set(actual["components"]["schemas"][name]["properties"]) != set(reference_schema["properties"]):
            raise ValueError(f"{name}: состав полей не соответствует контракту")
        if name == "StudentSummary" and generated != _journal_schema(
            reference_schema, expected["components"]["schemas"], request=False
        ):
            raise ValueError(f"{name}: проекция не соответствует контракту")
    for name in (
        "GradebookSemester",
        "GradebookSemesterList",
        "GradebookResult",
        "GradebookPublicationState",
        "GradebookAssessment",
        "GradebookSemesterDetail",
        "GradebookDisciplineDetail",
        "ProgramProgressStatus",
        "GradebookProgramProgress",
        "GradebookOfferingProgress",
        "GradebookOfferingAssessment",
        "RetakeState",
        "RetakeResponse",
        "RetakeList",
        "RetakeTransition",
    ):
        if actual["components"]["schemas"].get(name) != expected["components"]["schemas"][name]:
            raise ValueError(f"{name}: схема зачётки не соответствует контракту")


def verify_openapi_contract(actual: dict[str, Any]) -> None:
    """Сверить две эталонные спеки между собой и сгенерированную схему OpenAPI с ними."""
    spec_bytes = [path.read_bytes() for path in REFERENCE_SPECS]
    if spec_bytes[0] != spec_bytes[1]:
        raise ValueError("Эталонные OpenAPI-спеки в backend/openapi и docs/api различаются")

    act_components = actual.get("components", {}).get("schemas", {})
    for spec_path, raw_bytes in zip(REFERENCE_SPECS, spec_bytes, strict=True):
        expected = cast(dict[str, Any], yaml.safe_load(raw_bytes.decode("utf-8")))
        actual_paths = actual.get("paths", {})
        missing = {route for route in IMPLEMENTED_ROUTES if "get" not in actual_paths.get(route, {})}
        if missing:
            raise ValueError(f"{spec_path.name}: отсутствуют маршруты: {', '.join(sorted(missing))}")
        _verify_journal_contract(expected, actual)
        _verify_scoped_reads(expected, actual)
        for route in actual_paths.keys() | expected["paths"].keys():
            if route.startswith("/api/v1/teacher-docs") and actual_paths.get(route) != expected["paths"].get(
                route
            ):
                raise ValueError(f"{route}: контракт документов преподавателя не соответствует спецификации")
        for name, schema in actual["components"]["schemas"].items():
            if (
                name.startswith(("Doc", "Attachment", "Route", "ApprovalTask", "TaskDecision"))
                or name == "UploadForm"
            ) and schema != expected["components"]["schemas"].get(name):
                raise ValueError(f"{name}: схема документов преподавателя не соответствует спецификации")
        for route in (
            "/api/v1/sick-leaves",
            "/api/v1/sick-leaves/{sick_leave_id}",
            "/api/v1/sick-leaves/{sick_leave_id}/submit",
            "/api/v1/sick-leaves/{sick_leave_id}/absences",
            "/api/v1/sick-leaves/{sick_leave_id}/file",
            "/api/v1/journal/offerings/{offering_id}/attendance/{attendance_id}/respectful",
        ):
            if actual["paths"].get(route) != expected["paths"].get(route):
                raise ValueError(f"{route}: контракт справок не соответствует спецификации")
        for name, schema in actual["components"]["schemas"].items():
            if name.startswith(("SickLeave", "AttendanceRespectful")) and schema != expected["components"][
                "schemas"
            ].get(name):
                raise ValueError(f"{name}: схема справок не соответствует контракту")
        for route in actual_paths.keys() | expected["paths"].keys():
            if route.startswith("/api/v1/workload") and actual_paths.get(route) != expected["paths"].get(
                route
            ):
                raise ValueError(f"{route}: контракт нагрузки не соответствует спецификации")
            if route.startswith("/api/v1/reports/") and actual_paths.get(route) != expected["paths"].get(
                route
            ):
                raise ValueError(f"{route}: контракт отчётов не соответствует спецификации")
        exp_components = expected["components"]["schemas"]
        for name in act_components.keys() | exp_components.keys():
            if name.startswith("Workload") and act_components.get(name) != exp_components.get(name):
                raise ValueError(f"{name}: схема нагрузки не соответствует контракту")
            if name.startswith("Report") and act_components.get(name) != exp_components.get(name):
                raise ValueError(f"{name}: схема отчётов не соответствует контракту")
        for route, contract in expected["paths"].items():
            if route.startswith(("/api/v1/curriculum/", "/api/v1/trajectories/")):
                if actual_paths.get(route) != contract:
                    raise ValueError(f"{route}: контракт ИУП и траекторий не соответствует спецификации")
        for name in (
            "CreateTrajectory",
            "ElectiveChoiceView",
            "ElectiveRule",
            "IndividualPlanView",
            "JsonValue",
            "PlanItemView",
            "PlanWorkload",
            "RespondTrajectory",
            "TopicProgressView",
            "TrajectoryHistoryView",
            "TrajectoryProgressView",
            "TrajectoryProposalView",
            "TrajectoryView",
        ):
            if act_components.get(name) != expected["components"]["schemas"].get(name):
                raise ValueError(f"{name}: схема ИУП и траекторий не соответствует контракту")
        route = "/api/v1/gradebook/{student_id}/retakes/{attempt_id}/transitions"
        if actual["paths"].get(route) != expected["paths"][route]:
            raise ValueError("Контракт переходов пересдач не соответствует спецификации")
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
