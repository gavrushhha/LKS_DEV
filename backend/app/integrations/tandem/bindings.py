"""Проверка файла соответствий ЛКС и доступных для изменения типов НСИ."""

import argparse
import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter

from app.core.config import settings
from app.integrations.tandem.catalog import validate_field, writable_catalog
from app.integrations.tandem.client import BusError
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher

type Scalar = str | int | float | bool | None
type ValueMap = dict[str, dict[str, Scalar]]

SOURCE_MODELS = {
    model.__tablename__: model
    for model in (
        Grade,
        Attendance,
        Lesson,
        Offering,
        Statement,
        GradingScale,
        JournalStudent,
        ScheduleGroup,
        ScheduleRoom,
        ScheduleTeacher,
        ScheduleDiscipline,
    )
}
RESULT = "trJournalGroupEventStudentResult"
ASPECTS = {"grade": ("value", "gradeAsLong", int), "attendance": ("status", "absent", bool)}
LKS_OWNED = {"lesson", "offering", "statement", "grading_scale"}
# Постоянное пространство UUID ЛКС для вновь создаваемых результатов занятий.
RESULT_NAMESPACE = UUID("c72ccb49-023e-40f8-a96c-ba4bb7869f44")


class RecordConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    references: dict[str, UUID] = Field(default_factory=dict)


class TableConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity: str
    fields: dict[str, str] = Field(default_factory=dict)
    values: ValueMap = Field(default_factory=dict)
    records: dict[str, RecordConfig] = Field(default_factory=dict)
    use_local_id: StrictBool = False
    references_from: dict[str, str] = Field(default_factory=dict)


class ResultPair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lesson_id: UUID
    student_id: UUID
    grade_type: str = Field(min_length=1)
    eventID: UUID
    studentID: UUID
    id: UUID | None = None
    create: StrictBool = False

    @property
    def target_id(self) -> UUID:
        return self.id or uuid5(RESULT_NAMESPACE, f"{self.eventID}:{self.studentID}")


@dataclass(frozen=True)
class Binding:
    entity: str
    target_id: UUID
    references: dict[str, str]
    fields: dict[str, str]
    values: ValueMap
    allow_create: bool = True


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BusError("Повторяющийся ключ в JSON привязок")
        result[key] = value
    return result


def _is_reference(type_name: str) -> bool:
    return not type_name.startswith("string (") and type_name not in {
        "text",
        "long",
        "integer",
        "double",
        "boolean",
        "date",
        "timestamp",
        "URL",
    }


def _validate_profile(source: str, profile: TableConfig, attributes: dict[str, str]) -> None:
    fields = profile.fields
    if len(fields.values()) != len(set(fields.values())):
        raise BusError("Несколько колонок источника назначены одному полю НСИ")
    columns = SOURCE_MODELS[source].__table__.columns
    for column, field in fields.items():
        if column not in columns or field not in attributes or _is_reference(attributes[field]):
            raise BusError("Проверьте колонки источника и поля типа НСИ")
    if source in ASPECTS:
        key, target, kind = ASPECTS[source]
        values = profile.values.get(key, {})
        clear = profile.values.get("delete", {})
        extra_fields = {"comment": "comment"} if source == "grade" else {}
        if (
            profile.entity != RESULT
            or fields.items() - extra_fields.items()
            or not values
            or set(profile.values) - {key, "delete"}
            or set(clear) - {target, *fields.values()}
            or any(type(value) is not kind for value in values.values())
        ):
            raise BusError("Проверьте тип и правила преобразования результата занятия")
        for value in values.values():
            validate_field(RESULT, target, value)
        for attribute, value in clear.items():
            validate_field(RESULT, attribute, value)
    elif profile.entity == RESULT or profile.values.keys() - fields.keys():
        raise BusError("Правила результата занятия доступны для оценок и посещаемости")
    else:
        for column, value_map in profile.values.items():
            for value in value_map.values():
                validate_field(profile.entity, fields[column], value)
    if profile.use_local_id and source not in LKS_OWNED:
        raise BusError("Локальный UUID допустим только для собственных объектов ЛКС")
    if profile.references_from and not profile.use_local_id:
        raise BusError("Динамические ссылки требуют включённого правила use_local_id")


def _foreign_table(source: str, column: str) -> str:
    columns = SOURCE_MODELS[source].__table__.columns
    if column in columns:
        foreign = {fk.target_fullname.split(".")[-2] for fk in columns[column].foreign_keys}
        if len(foreign) == 1:
            return foreign.pop()
    raise BusError("Динамическая ссылка требует внешнего ключа локальной таблицы")


@dataclass
class Registry:
    records: dict[tuple[str, str], Binding]
    profiles: dict[str, TableConfig]
    result_pairs: dict[tuple[str, str], ResultPair]
    targets: dict[tuple[str, UUID], tuple[str, dict[str, str]]]


@lru_cache(maxsize=1)
def load_bindings(path: Path) -> Registry:
    """Загрузить проверенный файл один раз за запуск процесса."""
    try:
        catalog = writable_catalog()
        raw = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
        if not isinstance(raw, dict):
            raise ValueError
        rules = TypeAdapter(list[ResultPair]).validate_python(raw.pop("result_pairs", []))
        profiles = TypeAdapter(dict[str, TableConfig]).validate_python(raw)
    except (OSError, UnicodeError, ValueError) as exc:
        raise BusError("Не удалось прочитать файл справочника или привязок НСИ") from exc

    result: dict[tuple[str, str], Binding] = {}
    targets: dict[tuple[str, UUID], tuple[str, dict[str, str]]] = {}
    pairs: dict[tuple[str, str], UUID] = {}
    for source, profile in profiles.items():
        attributes = catalog.get(profile.entity)
        if source not in SOURCE_MODELS or attributes is None:
            raise BusError("Неизвестная локальная таблица или недоступный для изменения тип НСИ")
        _validate_profile(source, profile, attributes)
        for column, name in profile.references_from.items():
            parent = profiles.get(_foreign_table(source, column))
            if parent is None or parent.entity != attributes.get(name):
                raise BusError("Внешний ключ должен ссылаться на профиль подходящего типа НСИ")
        if len(set(profile.references_from.values())) != len(profile.references_from):
            raise BusError("Повтор динамической ссылки НСИ")
        seen: set[UUID] = set()
        for key, row in profile.records.items():
            if not source.startswith("schedule_"):
                try:
                    key = str(UUID(key))
                except ValueError as exc:
                    raise BusError("Локальный идентификатор должен быть UUID") from exc
            if not key or (source, key) in result or row.id in seen:
                raise BusError("Пустой или повторяющийся идентификатор привязки")
            seen.add(row.id)
            refs = {name: str(uid) for name, uid in row.references.items()}
            if any(name not in attributes or not _is_reference(attributes[name]) for name in refs):
                raise BusError("Ссылка отсутствует в структуре типа НСИ")
            if source in ASPECTS:
                if not {"eventID", "studentID"} <= refs.keys():
                    raise BusError("Для результата нужны GUID события и участника журнала")
                if pairs.setdefault((refs["eventID"], refs["studentID"]), row.id) != row.id:
                    raise BusError("Для события и участника назначено несколько GUID результата")
            elif not (profile.fields or refs):
                raise BusError("Назначьте поля или ссылки для типа НСИ")
            previous = targets.get((profile.entity, row.id))
            if previous is not None and not (
                {previous[0], source} == {"grade", "attendance"} and previous[1] == refs
            ):
                raise BusError("Конфликт привязок одного GUID НСИ")
            targets[profile.entity, row.id] = source, refs
            result[source, key] = Binding(profile.entity, row.id, refs, profile.fields, profile.values)
    result_pairs: dict[tuple[str, str], ResultPair] = {}
    remote_pairs: set[tuple[str, str]] = set()
    result_ids: set[UUID] = set()
    for rule in rules:
        if not (ASPECTS.keys() & profiles.keys()) or (rule.id is None) != rule.create:
            raise BusError("Правило результата требует профиль и либо известный GUID, либо create")
        local_pair = str(rule.lesson_id), str(rule.student_id)
        pair = str(rule.eventID), str(rule.studentID)
        target = rule.target_id
        explicit = targets.get((RESULT, target))
        if (
            local_pair in result_pairs
            or pair in remote_pairs
            or target in result_ids
            or pairs.get(pair, target) != target
            or (explicit and (explicit[1]["eventID"], explicit[1]["studentID"]) != pair)
        ):
            raise BusError("Пересекающиеся правила для результата занятия")
        result_pairs[local_pair] = rule
        remote_pairs.add(pair)
        result_ids.add(target)
    return Registry(result, profiles, result_pairs, targets)


def get_binding(source_table: str, record_id: str, payload: dict[str, object] | None = None) -> Binding:
    if not settings.tandem_bus_bindings_file:
        raise BusError("Не указан файл привязок НСИ")
    registry = load_bindings(Path(settings.tandem_bus_bindings_file))
    binding = registry.records.get((source_table, record_id))
    profile = registry.profiles.get(source_table)
    if payload is not None and profile and source_table in ASPECTS:
        rule = registry.result_pairs.get((str(payload.get("lesson_id")), str(payload.get("student_id"))))
        if rule:
            if source_table == "grade" and rule.grade_type != payload.get("grade_type"):
                raise BusError("Тип оценки не соответствует правилу результата занятия")
            if binding and binding.target_id != rule.target_id:
                raise BusError("Явная привязка расходится с правилом результата")
            explicit = registry.targets.get((RESULT, rule.target_id))
            if (
                explicit
                and (source_table, record_id) not in registry.records
                and any(
                    b.target_id == rule.target_id and table == source_table
                    for (table, _), b in registry.records.items()
                )
            ):
                raise BusError("Для этой части результата уже настроена ручная привязка")
            if binding:
                return replace(binding, allow_create=rule.create)
            refs = {"eventID": str(rule.eventID), "studentID": str(rule.studentID)}
            return Binding(
                RESULT, rule.target_id, refs, profile.fields, profile.values, allow_create=rule.create
            )
    if binding:
        return binding
    if profile and profile.use_local_id and payload is not None:
        target_id = UUID(record_id)
        if (profile.entity, target_id) in registry.targets:
            raise BusError("Локальный GUID уже назначен явной привязке")
        refs = {}
        for column, name in profile.references_from.items():
            foreign_source = _foreign_table(source_table, column)
            foreign_id = str(payload.get(column))
            parent_record = registry.records.get((foreign_source, foreign_id))
            if parent_record:
                refs[name] = str(parent_record.target_id)
            elif registry.profiles[foreign_source].use_local_id and payload.get(column):
                refs[name] = str(UUID(foreign_id))
            else:
                raise BusError("Нет подтверждённой привязки внешнего ключа")
        return Binding(profile.entity, target_id, refs, profile.fields, profile.values)
    raise BusError("Нет подтверждённой привязки локальной записи к НСИ")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    try:
        registry = load_bindings(parser.parse_args().path)
    except BusError as error:
        parser.exit(1, f"{error}\n")
    print(
        f"Профилей: {len(registry.profiles)}, записей: {len(registry.records)}, "
        f"пар: {len(registry.result_pairs)}"
    )
