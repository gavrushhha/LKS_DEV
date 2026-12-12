"""Типизированное чтение идентичности и настроек БРС без исполнения скрипта."""

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.core.errors import ApiError
from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT, GradingRules, JournalCoefficients, RuleEvent

JOURNAL_SQL = """
SELECT j.id::text AS journal_id, j.guid_p AS journal_guid,
       j.yearpart_id::text AS period_id, y.guid_p AS period_guid,
       p.guid_p AS registry_part_guid, b.guid_p AS registry_guid,
       b.owner_id::text AS owner_id, s.code_p AS grade_scale,
       ARRAY(SELECT g.group_id::text FROM public.tr_journal_group g
             WHERE g.journal_id=j.id AND g.removaldate_p IS NULL) AS group_ids
FROM public.tr_journal j
JOIN public.epp_year_part_t y ON y.id=j.yearpart_id
JOIN public.epp_reg_element_part_t p ON p.id=j.registryelementpart_id
JOIN public.epp_reg_base_t b ON b.id=p.registryelement_id
JOIN public.epp_c_gradescale_t s ON s.id=j.gradescale_id
WHERE j.guid_p::uuid=$1::uuid
LIMIT 2
"""
SETTINGS_SQL = """
WITH RECURSIVE lineage AS (
 SELECT id,parent_id,0 AS depth,ARRAY[id] AS visited FROM public.orgunit_t WHERE id=$1::bigint
 UNION ALL SELECT o.id,o.parent_id,l.depth+1,l.visited||o.id
 FROM lineage l JOIN public.orgunit_t o ON o.id=l.parent_id
 WHERE l.depth<16 AND NOT o.id=ANY(l.visited)
)
SELECT s.id::text AS settings_id,l.id::text AS orgunit_id,l.depth,
       md5(s.userscript_p) AS script_hash,
       ARRAY(SELECT id::text FROM lineage ORDER BY depth) AS orgunit_path
FROM lineage l JOIN public.tr_ou_settings s ON s.orgunit_id=l.id
WHERE s.eduyearpart_id=$2::bigint AND s.userscript_p IS NOT NULL
ORDER BY l.depth,s.id LIMIT 20
"""
COEFFICIENTS_SQL = """
SELECT d.usercode_p AS code,v.valueaslong_p AS raw_value,v.owner_id::text AS owner_id
FROM public.tr_brs_coef_val v JOIN public.tr_c_coef_def d ON d.id=v.definition_id
WHERE v.owner_id=$1::bigint AND v.detailowner_id IS NULL
ORDER BY d.usercode_p,v.id LIMIT 30
"""
EVENTS_SQL = """
SELECT e.id::text AS event_id,e.guid_p AS event_guid,m.id::text AS module_id,
       CASE WHEN a.id IS NOT NULL THEN 'action' WHEN l.id IS NOT NULL THEN 'load' ELSE 'other' END AS kind,
       v.valueaslong_p AS raw_weight,v.owner_id::text AS weight_owner_id
FROM public.tr_journal_module m JOIN public.tr_journal_event e ON e.journalmodule_id=m.id
LEFT JOIN public.tr_journal_event_action a ON a.id=e.id
LEFT JOIN public.tr_journal_event_load l ON l.id=e.id
LEFT JOIN public.tr_c_coef_def d ON d.usercode_p='current_control_weight'
LEFT JOIN public.tr_brs_coef_val v ON v.owner_id=e.id AND v.definition_id=d.id AND v.detailowner_id IS NULL
WHERE m.journal_id=$1::bigint ORDER BY m.priority_p,e.number_p,e.id LIMIT 2001
"""
STUDENTS_SQL = """
SELECT g.journal_id::text AS journal_id,g.group_id::text AS group_id,
       r.guid_p AS student_guid,w.id::text AS wpe_id,w.guid_p AS wpe_guid
FROM public.tr_journal_group g
JOIN public.tr_journal_group_student gs ON gs.group_id=g.id
JOIN public.epp_student_wpe_t w ON w.id=gs.studentwpe_id
JOIN public.personrole_t r ON r.id=w.student_id
WHERE g.journal_id=$1::bigint AND g.group_id=$2::bigint AND g.removaldate_p IS NULL
  AND r.guid_p::uuid=ANY($3::uuid[])
ORDER BY w.id LIMIT 101
"""


class RuleSourceClient(Protocol):
    """Общий read-only транспорт запросов к Тандему."""

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Получить ограниченную выборку в read-only транзакции."""
        ...


class SourceJournal(BaseModel):
    """Внешняя идентичность реализации без персональных записей."""

    model_config = ConfigDict(extra="forbid")
    journal_id: str
    journal_guid: UUID
    period_id: str
    period_guid: UUID
    registry_part_guid: UUID
    registry_guid: UUID
    owner_id: str
    grade_scale: str
    group_ids: tuple[str, ...]


class SourceStudent(BaseModel):
    """Связь уже запрошенного GUID с журналом и группой без ФИО и оценок."""

    model_config = ConfigDict(extra="forbid")
    journal_id: str
    group_id: str
    student_guid: UUID
    wpe_id: str
    wpe_guid: UUID


@dataclass(frozen=True)
class LocalRuleBinding:
    """Явное соответствие локальной реализации и колонок источника."""

    offering_id: UUID
    period_id: UUID
    curriculum_unit_id: UUID
    group_id: str
    lesson_events: dict[UUID, UUID]


def decode_coefficient(raw: int | None) -> float | None:
    """Преобразовать source valueaslong с четырьмя десятичными знаками."""
    return raw / 10000.0 if raw is not None else None


def decode_mark(raw: int | None) -> float | None:
    """Преобразовать gradeaslong с двумя знаками, отдельно от масштаба коэффициента."""
    return raw / 100.0 if raw is not None else None


class GradingRuleSource:
    """Проверка привязок и выбор поддерживаемого ближайшего скрипта по учебному периоду."""

    def __init__(self, client: RuleSourceClient) -> None:
        """Принять общий клиент с READ ONLY, таймаутом и бюджетом запросов."""
        self._client = client

    async def read_students(
        self, rules: GradingRules, group_id: str, student_ids: tuple[UUID, ...]
    ) -> tuple[SourceStudent, ...]:
        """Проверить только уже известные локальные GUID в указанном журнале и группе."""
        if len(student_ids) > 100:
            raise ApiError(503, "brs_mapping_limit", "Проверять контингент нужно пакетами не более 100 GUID")
        if not student_ids:
            return ()
        rows = await self._client.fetch(
            STUDENTS_SQL, int(rules.source_journal_id), int(group_id), list(student_ids)
        )
        students = tuple(SourceStudent.model_validate(row) for row in rows)
        if len(students) != len(student_ids) or {s.student_guid for s in students} != set(student_ids):
            raise ApiError(
                503, "brs_mapping_inconsistent", "Контингент локальной группы не подтверждён источником"
            )
        if any(s.journal_id != rules.source_journal_id or s.group_id != group_id for s in students):
            raise ApiError(
                503, "brs_mapping_inconsistent", "Источник вернул связь другого журнала или группы"
            )
        return students

    async def read(self, journal_guid: UUID, binding: LocalRuleBinding) -> GradingRules:
        """Прочитать реальные настройки, проверив период, дисциплину, группу и колонки."""
        journals = await self._client.fetch(JOURNAL_SQL, journal_guid)
        if len(journals) != 1:
            raise ApiError(503, "brs_mapping_inconsistent", "Журнал источника не определён однозначно")
        journal = SourceJournal.model_validate(journals[0])
        if (
            binding.period_id != journal.period_guid
            or binding.curriculum_unit_id not in {journal.registry_part_guid, journal.registry_guid}
            or binding.group_id not in journal.group_ids
        ):
            raise ApiError(
                503,
                "brs_mapping_inconsistent",
                "Период, дисциплина или группа не совпадает с журналом источника",
            )
        settings = await self._client.fetch(SETTINGS_SQL, int(journal.owner_id), int(journal.period_id))
        if not settings:
            raise ApiError(
                503, "brs_rules_unavailable", "Нет применимых настроек БРС для подразделения и периода"
            )
        selected = settings[0]
        if len([s for s in settings if s["depth"] == selected["depth"]]) != 1:
            raise ApiError(503, "brs_rules_inconsistent", "Настройки одного уровня неоднозначны")
        if selected["script_hash"] not in {WEIGHTED_SCRIPT, AVERAGE_SCRIPT}:
            raise ApiError(503, "brs_rules_unsupported", "Версия скрипта БРС не поддерживается")
        raw_coefficients = await self._client.fetch(COEFFICIENTS_SQL, int(journal.journal_id))
        if len({row["code"] for row in raw_coefficients}) != len(raw_coefficients):
            raise ApiError(503, "brs_rules_inconsistent", "Неоднозначные коэффициенты реализации")
        required = {"answer_weight", "attendance_weight", "control_action_weight", "use_brs_in_session"}
        if selected["script_hash"] == WEIGHTED_SCRIPT and not required <= {
            row["code"] for row in raw_coefficients
        }:
            raise ApiError(
                503, "brs_rules_unavailable", "Нет подтверждённых эффективных коэффициентов реализации"
            )
        # getDefaultCoefficientValues не доказывает runtime-наследование: не назначать эти числа здесь.
        values: dict[str, float | bool | None] = {}
        owners: dict[str, str] = {}
        for row in raw_coefficients:
            code = row["code"]
            if code in {"answer_weight", "attendance_weight", "control_action_weight", "use_brs_in_session"}:
                if row["raw_value"] is None:
                    raise ApiError(
                        503, "brs_rules_inconsistent", "Коэффициент имеет непредставимое пустое значение"
                    )
                if code == "use_brs_in_session":
                    if row["raw_value"] not in (None, 0, 1):
                        raise ApiError(
                            503, "brs_rules_inconsistent", "Непредставимое булево значение коэффициента"
                        )
                    values[code] = bool(row["raw_value"]) if row["raw_value"] is not None else None
                else:
                    values[code] = decode_coefficient(row["raw_value"])
                owners[code] = row["owner_id"]
        coefficients = JournalCoefficients.model_validate(values | {"owners": owners})
        events = await self._client.fetch(EVENTS_SQL, int(journal.journal_id))
        if len(events) > 2000 or len({row["event_id"] for row in events}) != len(events):
            raise ApiError(
                503, "brs_rules_inconsistent", "Структура событий превышает лимит или неоднозначна"
            )
        by_guid = {UUID(row["event_guid"]): row for row in events}
        if not set(binding.lesson_events.values()) <= set(by_guid):
            raise ApiError(503, "brs_mapping_inconsistent", "Занятие связано с чужой колонкой источника")
        reverse = {source: local for local, source in binding.lesson_events.items()}
        if len(reverse) != len(binding.lesson_events):
            raise ApiError(
                503, "brs_mapping_inconsistent", "Колонка источника неоднозначно связана с занятиями"
            )
        scale = {"scale2": "SCALE_2", "scale5": "SCALE_5"}.get(journal.grade_scale)
        if scale is None:
            raise ApiError(503, "brs_rules_unsupported", "Шкала источника не поддерживается расчётом")
        return GradingRules.model_validate(
            {
                "script_hash": selected["script_hash"],
                "source_journal_id": journal.journal_id,
                "source_journal_guid": journal.journal_guid,
                "source_period_id": journal.period_id,
                "source_period_guid": journal.period_guid,
                "source_registry_part_guid": journal.registry_part_guid,
                "source_registry_guid": journal.registry_guid,
                "source_orgunit_id": selected["orgunit_id"],
                "source_settings_id": selected["settings_id"],
                "orgunit_path": selected["orgunit_path"],
                "grade_scale": scale,
                "coefficients": coefficients,
                "events": [
                    RuleEvent(
                        lesson_id=reverse.get(UUID(row["event_guid"])),
                        source_event_id=row["event_id"],
                        source_event_guid=UUID(row["event_guid"]),
                        module_id=row["module_id"],
                        kind=row["kind"],
                        weight=decode_coefficient(row["raw_weight"]),
                        weight_owner_id=row["weight_owner_id"],
                    )
                    for row in events
                ],
            }
        )
