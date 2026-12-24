"""Чтение часов индивидуального плана по подтверждённой области дисциплины."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.core.errors import ApiError
from app.source.tandem.client import TandemClient, TandemReadSnapshot

_PART_LIMIT = 512
_ROW_LIMIT = 10_000

_SOURCE_KEYS_SQL = """
SELECT
    ARRAY(
        SELECT pps.id
        FROM public.pps_entry_base_t pps
        JOIN public.personrole_t teacher_role ON teacher_role.id = pps.id
        WHERE replace(lower(teacher_role.guid_p), '-', '') = $1
        LIMIT 2
    ) AS teachers,
    ARRAY(
        SELECT ARRAY[period.year_id, period.part_id]
        FROM public.epp_year_part_t period
        WHERE replace(lower(period.guid_p), '-', '') = $2
        LIMIT 2
    ) AS periods,
    ARRAY(
        SELECT part.id
        FROM public.epp_reg_element_part_t part
        JOIN public.epp_reg_base_t registry ON registry.id = part.registryelement_id
        WHERE replace(lower(part.guid_p), '-', '') = $3
           OR replace(lower(registry.guid_p), '-', '') = $3
        LIMIT $4
    ) AS parts
"""

_PLAN_KEYS_SQL = """
SELECT item.id, item.indplan_id, item.yearpart_id, item.eppregistryelementpart_id AS part_id,
       flow.edugroup_id AS group_id, flow.registryelementpart_id AS group_item_part_id,
       EXISTS (
           SELECT 1 FROM public.epl_ind_plan_2_planned_pps_t link
           JOIN public.epl_pl_pps_t planned_pps ON planned_pps.id = link.plannedpps_id
           WHERE link.id = item.eplindplan2plannedppsrel_id
             AND link.indplan_id = item.indplan_id
             AND link.plannedpps_id = allocation.pps_id
             AND planned_pps.ppsentry_id = plan.pps_id
       ) AS confirmed_assignment
FROM public.epl_time_item_edu_load_t item
JOIN public.epl_ind_plan_t plan ON plan.id = item.indplan_id
LEFT JOIN public.epl_pl_pps_time_item_t allocation ON allocation.id = item.eplplannedppstimeitem_id
LEFT JOIN public.epl_edu_group_time_item_t flow ON flow.id = allocation.timeitem_id
WHERE plan.pps_id = $1
  AND plan.eppyear_id = $2
  AND plan.archival_p IS NOT TRUE
  AND (item.eppregistryelementpart_id = ANY($3::bigint[])
       OR flow.registryelementpart_id = ANY($3::bigint[])
       OR EXISTS (
           SELECT 1 FROM public.epl_edu_group_t planned_group
           WHERE planned_group.id = flow.edugroup_id
             AND planned_group.registryelementpart_id = ANY($3::bigint[])
       ))
LIMIT $4
"""

_GROUP_LINKS_SQL = """
SELECT flow.id, flow.yearpart_id, flow.registryelementpart_id AS part_id,
       EXISTS (
           SELECT 1 FROM public.eppedugroupcache_t cache
           WHERE cache.realedugroup_id = flow.realgroup_id AND cache.group_id IS NOT NULL
       ) AS has_group,
       EXISTS (
           SELECT 1 FROM public.eppedugroupcache_t cache
           WHERE cache.realedugroup_id = flow.realgroup_id AND cache.group_id = $2
       ) AS selected_group
FROM public.epl_edu_group_t flow
WHERE flow.id = ANY($1::bigint[])
"""

_AMOUNTS_SQL = """
WITH plan AS (
    SELECT id, indplan_id, timeamountaslong_p
    FROM public.epl_time_item_edu_load_t
    WHERE id = ANY($1::bigint[])
), fact AS (
    SELECT execution.timeamountaslong_p AS amount, execution.indplan_id AS actual_plan,
           plan.indplan_id AS expected_plan
    FROM plan
    JOIN public.epl_t_i_exec_edu_load_t link ON link.epltimeitemeduload_id = plan.id
    JOIN public.epl_t_i_exec_t execution ON execution.id = link.id
    WHERE execution.executed_p IS TRUE
)
SELECT (SELECT count(*) FROM plan WHERE timeamountaslong_p IS NOT NULL) AS plan_rows,
       (SELECT sum(timeamountaslong_p) FROM plan) AS planned,
       (SELECT coalesce(sum(amount), 0) FROM fact) AS actual,
       EXISTS (SELECT 1 FROM fact WHERE amount IS NULL OR actual_plan IS DISTINCT FROM expected_plan)
           AS inconsistent_fact
"""


@dataclass(frozen=True)
class WorkloadAmounts:
    """Плановые и исполненные часы в сотых долях единицы."""

    planned: int
    actual: int


def _source_mismatch() -> ApiError:
    return ApiError(503, "report_workload_unmapped", "Нагрузку не удалось однозначно связать с дисциплиной")


def _matched_rows(
    rows: Sequence[Mapping[str, Any]],
    groups: Sequence[Mapping[str, Any]],
    period_part: int,
    discipline_parts: Sequence[int],
    *,
    allow_empty: bool = False,
) -> list[int]:
    by_id = {group["id"]: group for group in groups}
    selected: list[int] = []
    plans: set[int] = set()
    parts: set[int] = set()
    for row in rows:
        group = by_id.get(row["group_id"])
        row_period = row["yearpart_id"]
        group_period = group["yearpart_id"] if group is not None else None
        if row_period not in (None, period_part) and group_period != period_part:
            continue
        if row_period is None and group_period not in (None, period_part):
            continue
        if group is not None and group["has_group"] and not group["selected_group"]:
            continue
        if (
            group is None
            or not group["selected_group"]
            or row_period != period_part
            or group_period != period_part
            or not row["confirmed_assignment"]
            or row["part_id"] not in discipline_parts
            or row["part_id"] != group["part_id"]
            or row["part_id"] != row["group_item_part_id"]
        ):
            raise _source_mismatch()
        selected.append(row["id"])
        plans.add(row["indplan_id"])
        parts.add(row["part_id"])
    if not selected and allow_empty:
        return []
    if len(plans) != 1 or len(parts) != 1:
        raise _source_mismatch()
    return selected


@dataclass(frozen=True)
class WorkloadSelection:
    """Ключи подтверждённой части дисциплины и строк индивидуального плана."""

    teacher: int
    part: int
    items: list[int]


async def select_workload(
    snapshot: TandemReadSnapshot,
    teacher_id: UUID,
    curriculum_unit_id: UUID,
    period_id: UUID,
    group_id: int,
    fallback_part: UUID | None = None,
) -> WorkloadSelection:
    """Проверить привязки преподавателя, части, периода и академической группы."""
    (keys,) = await snapshot.fetch(
        _SOURCE_KEYS_SQL, teacher_id.hex, period_id.hex, curriculum_unit_id.hex, _PART_LIMIT + 1
    )
    source_parts = keys["parts"]
    if len(keys["teachers"]) != 1 or len(keys["periods"]) != 1 or not 0 < len(source_parts) <= _PART_LIMIT:
        raise _source_mismatch()
    source_year, source_part = keys["periods"][0]
    if source_year is None or source_part is None:
        raise _source_mismatch()
    plan_rows = await snapshot.fetch(
        _PLAN_KEYS_SQL, keys["teachers"][0], source_year, source_parts, _ROW_LIMIT + 1
    )
    if len(plan_rows) > _ROW_LIMIT:
        raise _source_mismatch()
    group_ids = sorted({row["group_id"] for row in plan_rows if row["group_id"] is not None})
    groups = await snapshot.fetch(_GROUP_LINKS_SQL, group_ids, group_id)
    selected = _matched_rows(
        plan_rows, groups, source_part, source_parts, allow_empty=fallback_part is not None
    )
    if not selected and fallback_part is not None:
        # Для замены без собственного плана ещё раз сверяем часть действующего
        # назначения. Ошибка исходных связей выше не является пустым планом.
        parts = await snapshot.fetch(
            """
            SELECT id FROM public.epp_reg_element_part_t
            WHERE id = ANY($1::bigint[]) AND replace(lower(guid_p), '-', '') = $2
            LIMIT 2
            """,
            source_parts,
            fallback_part.hex,
        )
        if len(parts) != 1:
            raise _source_mismatch()
        return WorkloadSelection(keys["teachers"][0], parts[0]["id"], [])
    part = next(row["part_id"] for row in plan_rows if row["id"] == selected[0])
    return WorkloadSelection(keys["teachers"][0], part, selected)


class TandemWorkloadReader:
    """Подтверждённая проекция учебных часов без чтения имён и состава групп."""

    def __init__(self, client: TandemClient) -> None:
        """Принять общий клиент источника только для чтения."""
        self._client = client

    async def read(
        self, teacher_id: UUID, curriculum_unit_id: UUID, period_id: UUID, group_id: int
    ) -> WorkloadAmounts:
        """Сопоставить часы выбранной дисциплины, периода, преподавателя и группы."""
        await self._client.connect()
        async with self._client.read_snapshot() as snapshot:
            selection = await select_workload(snapshot, teacher_id, curriculum_unit_id, period_id, group_id)
            selected = selection.items
            (amounts,) = await snapshot.fetch(_AMOUNTS_SQL, selected)
        if amounts["plan_rows"] != len(selected) or amounts["inconsistent_fact"]:
            raise _source_mismatch()
        return WorkloadAmounts(int(amounts["planned"]), int(amounts["actual"]))
