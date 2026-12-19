"""Чтение дисциплин назначенного плана Тандема за подтверждённый учебный год."""

import json
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator

from app.schemas.curriculum import (
    Credits,
    CurriculumInput,
    CurriculumItemSnapshot,
    CurriculumSnapshot,
    CurriculumSourceKind,
    Hours,
    Year,
)
from app.source.tandem.client import TandemClient
from app.source.tandem.curriculum import CurriculumSourceUnavailable

_ASSIGNMENTS = """
    SELECT assignment.id, assignment.block_id, assignment.customeduplan_id,
           assignment.guid_p AS plan_guid, version.guid_p AS version_guid,
           version.loadpresentationinweeks_p AS load_in_weeks,
           (version.hoursi_p IS TRUE OR version.hourse_p IS TRUE) AS separate_load_parts,
           (block.eduplanversion_id = version.id AND
            (assignment.customeduplan_id IS NULL OR individual.epvblock_id = block.id)) AS consistent_block,
           transaction_timestamp() AS observed_at
    FROM public.personrole_t AS role
    JOIN public.student_t AS student ON student.id = role.id
    JOIN public.epp_student_eduplanversion_t AS assignment ON assignment.student_id = student.id
    LEFT JOIN public.epp_eduplan_ver_t AS version ON version.id = assignment.eduplanversion_id
    LEFT JOIN public.epp_eduplan_verblock_t AS block ON block.id = assignment.block_id
    LEFT JOIN public.epp_custom_eduplan_t AS individual ON individual.id = assignment.customeduplan_id
    WHERE role.guid_p = $1 AND assignment.removaldate_p IS NULL
    LIMIT 2
"""

_PERIODS = """
    SELECT period.intvalue_p AS term_number, workplan.parent_id AS block_id, EXISTS (
        SELECT 1
        FROM public.epp_wprow_t AS actual
        LEFT JOIN public.epp_wprow_regel_t AS actual_item ON actual_item.id = actual.id
        LEFT JOIN public.epp_epvrow_regel_t AS expected_item ON expected_item.id = actual.sourcerow_id
        LEFT JOIN public.epp_epvrow_base_t AS expected_base ON expected_base.id = expected_item.id
        LEFT JOIN public.epp_c_reg_struct_t AS kind ON kind.id = expected_item.registryelementtype_id
        LEFT JOIN public.epp_reg_discipline_t AS expected_discipline
               ON expected_discipline.id = expected_item.registryelement_id
        LEFT JOIN public.epp_reg_element_part_t AS part ON part.id = actual_item.registryelementpart_id
        LEFT JOIN public.epp_reg_discipline_t AS actual_discipline
               ON actual_discipline.id = part.registryelement_id
        WHERE actual.workplan_id = link.workplan_id
          AND (kind.code_p = 'eppRegistryDiscipline' OR kind.code_p LIKE 'eppRegistryDiscipline.%'
               OR expected_discipline.id IS NOT NULL OR actual_discipline.id IS NOT NULL)
          AND (expected_base.owner_id IS DISTINCT FROM workplan.parent_id
               OR part.registryelement_id IS DISTINCT FROM expected_item.registryelement_id)
    ) AS has_unmatched_discipline
    FROM public.epp_student_workplan_t AS link
    LEFT JOIN public.epp_workplan_version_t AS variant ON variant.id = link.workplan_id
    JOIN public.epp_workplan_t AS workplan ON workplan.id = COALESCE(variant.parent_id, link.workplan_id)
    JOIN public.epp_year_epp_t AS calendar ON calendar.id = workplan.year_id
    JOIN public.educationyear_t AS edu_year ON edu_year.id = calendar.educationyear_id
    LEFT JOIN public.term_t AS period ON period.id = workplan.term_id
    WHERE link.studenteduplanversion_id = $1 AND link.removaldate_p IS NULL AND edu_year.intvalue_p = $2
    LIMIT 33
"""

_PLAN_ROWS = """
    SELECT row_term.id AS term_row_id, base.guid_p AS item_guid, discipline.id AS discipline_id,
           COALESCE(NULLIF(btrim(distribution.title_p), ''), NULLIF(btrim(registry.title_p), '')) AS title,
           kind.code_p AS kind_code,
           kind.selectedbystudent_p AS selected_by_student,
           base.excludedfromload_p IS TRUE AS outside_load,
           effective_term.intvalue_p AS term_number,
           total.n AS total_count, total.hours, total.has_additional_hours, row_term.labor_p AS labor
    FROM public.epp_epvrow_base_t AS base
    JOIN public.epp_epvrow_distr_t AS distribution ON distribution.id = base.id
    JOIN public.epp_epvrow_regel_t AS record ON record.id = distribution.id
    LEFT JOIN public.epp_c_reg_struct_t AS kind ON kind.id = record.registryelementtype_id
    JOIN public.epp_epvrowterm_t AS row_term ON row_term.row_id = distribution.id
    LEFT JOIN public.epp_reg_base_t AS registry ON registry.id = record.registryelement_id
    LEFT JOIN public.epp_reg_discipline_t AS discipline ON discipline.id = registry.id
    LEFT JOIN public.epp_custom_eduplan_row_term_t AS change
           ON change.epvrowterm_id = row_term.id AND change.customeduplan_id = $2
    LEFT JOIN public.term_t AS base_term ON base_term.id = row_term.term_id
    LEFT JOIN public.term_t AS effective_term
           ON effective_term.id = COALESCE(change.newterm_id, row_term.term_id)
    LEFT JOIN LATERAL (
        SELECT count(*) AS n, max(load.hours_p) AS hours,
               bool_or(load.hoursi_p <> 0 OR load.hourse_p <> 0) IS TRUE AS has_additional_hours
        FROM public.epp_epvrowterm_load_t AS load
        JOIN public.epp_c_loadtype_t AS load_kind ON load_kind.id = load.loadtype_id
        WHERE load.rowterm_id = row_term.id AND load_kind.catalogcode_p = 'eppELoadType'
              AND load_kind.code_p = '4'
    ) AS total ON TRUE
    WHERE base.owner_id = $1 AND change.excluded_p IS NOT TRUE
          AND (kind.code_p = 'eppRegistryDiscipline' OR kind.code_p LIKE 'eppRegistryDiscipline.%'
               OR kind.selectedbystudent_p IS TRUE OR discipline.id IS NOT NULL)
          AND (effective_term.intvalue_p = ANY($3::integer[]) OR
               (effective_term.intvalue_p IS NULL AND
                (base_term.intvalue_p IS NULL OR base_term.intvalue_p = ANY($3::integer[]))))
    ORDER BY base.id, row_term.id
    LIMIT 1001
"""


TermNumber = Annotated[int, Field(ge=1, le=28)]


class NativeCurriculumRules(CurriculumInput):
    """Подтверждённая привязка версии Тандема к ОП ЛКС и правила годовой нагрузки."""

    program_id: UUID
    source_version_id: UUID
    year: Year
    term_numbers: Annotated[list[TermNumber], Field(min_length=1, max_length=28)]
    max_hours: Hours
    max_credits: Credits
    labor_unit: Literal["credit_hundredths"]

    @model_validator(mode="after")
    def check_term_numbers(self) -> Self:
        """Проверить неповторяющиеся номера ожидаемых семестров."""
        if len(set(self.term_numbers)) != len(self.term_numbers):
            raise ValueError("Ожидаемые семестры не должны повторяться")
        return self


class _Assignment(BaseModel):
    id: int
    block_id: int
    customeduplan_id: int | None
    plan_guid: UUID
    version_guid: UUID
    load_in_weeks: bool | None
    separate_load_parts: Literal[False]
    consistent_block: Literal[True]
    observed_at: AwareDatetime


class _PlanRow(BaseModel):
    term_row_id: int
    item_guid: UUID
    discipline_id: int | None
    title: str
    kind_code: str
    selected_by_student: Literal[False]
    outside_load: Literal[False]
    term_number: TermNumber
    total_count: Literal[1]
    hours: int
    has_additional_hours: Literal[False]
    labor: int


def _curriculum_row(parts: list[_PlanRow]) -> CurriculumItemSnapshot:
    first = parts[0]
    if first.discipline_id is None or any(
        part.discipline_id != first.discipline_id or part.title != first.title for part in parts
    ):
        raise CurriculumSourceUnavailable("Дисциплина строки плана не подтверждена")
    if any(
        (
            part.kind_code != "eppRegistryDiscipline"
            and not part.kind_code.startswith("eppRegistryDiscipline.")
        )
        or part.hours < 0
        or part.hours % 100 != 0
        or part.labor < 0
        for part in parts
    ):
        raise CurriculumSourceUnavailable("Нагрузка строки не соответствует формату учебного плана")
    return CurriculumItemSnapshot(
        source_item_id=str(first.item_guid),
        discipline_id=str(first.discipline_id),
        title=first.title,
        hours=sum(part.hours for part in parts) // 100,
        credits=(Decimal(sum(part.labor for part in parts)) / 100).quantize(Decimal("0.01")),
    )


def _snapshot(
    student_id: UUID, rules: NativeCurriculumRules, assignment: _Assignment, rows: list[_PlanRow]
) -> CurriculumSnapshot:
    if not rows or len(rows) > 1000 or len({row.term_row_id for row in rows}) != len(rows):
        raise CurriculumSourceUnavailable("Строки плана отсутствуют, неоднозначны или превышают лимит")
    if {row.term_number for row in rows} != set(rules.term_numbers):
        raise CurriculumSourceUnavailable("По части семестров нет подтверждённых дисциплин")
    parts: dict[UUID, list[_PlanRow]] = defaultdict(list)
    for row in rows:
        parts[row.item_guid].append(row)
    items = [_curriculum_row(parts[key]) for key in sorted(parts)]
    snapshot = CurriculumSnapshot(
        student_id=student_id,
        program_id=rules.program_id,
        year=rules.year,
        source_plan_id=str(assignment.plan_guid),
        source_revision="pending",
        source_updated_at=assignment.observed_at,
        max_hours=rules.max_hours,
        max_credits=rules.max_credits.quantize(Decimal("0.01")),
        items=items,
    )
    content = snapshot.model_dump(mode="json", exclude={"source_revision", "source_updated_at"})
    content["source_version_id"] = str(assignment.version_guid)
    stable_payload = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    snapshot.source_revision = f"tandem-native:{sha256(stable_payload.encode()).hexdigest()}"
    return snapshot


class NativeTandemCurriculumSource:
    """Сборка проверяемой дисциплинарной части ИУП без внешнего представления."""

    kind: CurriculumSourceKind = "native"

    def __init__(self, client: TandemClient, rules: NativeCurriculumRules) -> None:
        """Получить общий пул и подтверждённые правила ОП на год."""
        self._client = client
        self._rules = rules

    async def read_curriculum(self, student_id: UUID, year: int) -> CurriculumSnapshot | None:
        """Собрать один ИУП в согласованном read-only снимке."""
        if year != self._rules.year:
            raise CurriculumSourceUnavailable("Не заданы подтверждённые правила для запрошенного года")
        try:
            await self._client.connect()
            async with self._client.read_snapshot() as source:
                assigned = await source.fetch(_ASSIGNMENTS, str(student_id))
                if not assigned:
                    return None
                if len(assigned) != 1:
                    raise CurriculumSourceUnavailable("Действующее назначение учебного плана неоднозначно")
                assignment = _Assignment.model_validate(assigned[0])
                if (
                    assignment.load_in_weeks is not False
                    or assignment.version_guid != self._rules.source_version_id
                ):
                    raise CurriculumSourceUnavailable(
                        "Версия учебного плана или единицы нагрузки не подтверждены"
                    )
                periods = await source.fetch(_PERIODS, assignment.id, year)
                term_numbers = self._rules.term_numbers
                if (
                    len(periods) != len(term_numbers)
                    or {period["term_number"] for period in periods} != set(term_numbers)
                    or any(period["block_id"] != assignment.block_id for period in periods)
                ):
                    raise CurriculumSourceUnavailable(
                        "Рабочие планы учебного года не подтверждают набор семестров"
                    )
                if any(period["has_unmatched_discipline"] for period in periods):
                    raise CurriculumSourceUnavailable(
                        "Дисциплина рабочего плана не сопоставлена со строкой блока"
                    )
                rows = await source.fetch(
                    _PLAN_ROWS, assignment.block_id, assignment.customeduplan_id, term_numbers
                )
                return _snapshot(
                    student_id, self._rules, assignment, [_PlanRow.model_validate(row) for row in rows]
                )
        except ValidationError as exc:
            raise CurriculumSourceUnavailable(
                "Данные плана выходят за пределы подтверждённого контракта"
            ) from exc
        except (OSError, TimeoutError, ValueError, asyncpg.PostgresError) as exc:
            raise CurriculumSourceUnavailable("Источник учебных планов недоступен") from exc
