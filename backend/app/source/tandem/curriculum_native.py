"""Чтение назначенного плана Тандема за подтверждённый учебный год."""

import json
from collections import defaultdict
from dataclasses import dataclass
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
    CurriculumOfferingKey,
    CurriculumSnapshot,
    CurriculumSourceKind,
    ElectiveRule,
    Hours,
    PlanItemKind,
    Year,
)
from app.source.tandem.client import TandemClient
from app.source.tandem.curriculum import CurriculumSourceUnavailable
from app.source.tandem.curriculum_native_queries import (
    ASSIGNMENTS,
    CREDIT_TRANSFERS,
    PERIODS,
    PLAN_ROWS,
    PROGRAM,
)

TermNumber = Annotated[int, Field(ge=1, le=28)]
type _Load = tuple[int, int]


class NativeCurriculumRules(CurriculumInput):
    """Подтверждённая привязка версии Тандема к ОП ЛКС и правила годовой нагрузки."""

    program_id: UUID | None = None
    source_program_id: UUID | None = None
    source_version_id: UUID
    year: Year
    term_numbers: Annotated[list[TermNumber], Field(min_length=1, max_length=28)]
    max_hours: Hours
    max_credits: Credits
    expected_hours: Hours | None = None
    expected_credits: Credits | None = None
    standard_without_credit_transfers: bool = False
    elective_group_ids: set[UUID] = Field(default_factory=set)
    electives_open_at: AwareDatetime | None = None
    electives_close_at: AwareDatetime | None = None
    labor_unit: Literal["credit_hundredths"]

    @model_validator(mode="after")
    def check_rules(self) -> Self:
        """Проверить неповторяющиеся семестры и пары подтверждённых границ."""
        if self.program_id is None and self.source_program_id is None:
            raise ValueError("Требуется подтверждённая привязка образовательной программы")
        if len(set(self.term_numbers)) != len(self.term_numbers):
            raise ValueError("Ожидаемые семестры не должны повторяться")
        if (self.expected_hours is None) != (self.expected_credits is None):
            raise ValueError("Утверждённые часы и зачётные единицы задаются вместе")
        if (self.electives_open_at is None) != (self.electives_close_at is None) or (
            self.electives_open_at is not None
            and self.electives_close_at is not None
            and self.electives_open_at >= self.electives_close_at
        ):
            raise ValueError("Нужно корректное окно записи")
        return self


class _Assignment(BaseModel):
    id: int
    student_id: int
    block_id: int
    regular_block_id: int | None
    customeduplan_id: int | None
    plan_guid: UUID
    version_guid: UUID
    load_in_weeks: bool | None
    separate_load_parts: Literal[False]
    consistent_block: Literal[True]
    observed_at: AwareDatetime


class _PlanRow(BaseModel):
    term_row_id: int
    row_id: int
    item_guid: UUID
    parent_id: int | None
    parent_is_group: bool
    is_group: bool
    group_size: int | None
    registry_id: int | None
    registry_guid: str | None
    part_guid: str | None
    period_guid: str | None
    discipline_id: int | None
    practice_id: int | None
    attestation_id: int | None
    title: str | None
    kind_code: str | None
    selected_by_student: bool | None
    outside_load: bool
    term_number: TermNumber
    total_count: int
    hours: int | None
    has_additional_hours: bool
    has_recorded_load: bool
    labor: int | None


@dataclass(frozen=True)
class _Part:
    row: _PlanRow
    kind: PlanItemKind
    load: _Load
    elective_group: str | None
    elective_option: str | None


def _load(row: _PlanRow, *, empty_facultative: bool = False) -> _Load:
    if empty_facultative and row.labor == 0 and not row.has_recorded_load and row.total_count == 0:
        return 0, 0
    if (
        row.outside_load
        or row.total_count != 1
        or row.has_additional_hours
        or row.hours is None
        or row.labor is None
        or row.hours < 0
        or row.hours % 100 != 0
        or row.labor < 0
    ):
        raise CurriculumSourceUnavailable("Нагрузка строки не соответствует формату учебного плана")
    return row.hours, row.labor


def _item_kind(row: _PlanRow) -> PlanItemKind:
    code = row.kind_code or ""
    if code == "27" and row.discipline_id is not None:
        return "facultative"
    if row.discipline_id is not None and (
        code == "eppRegistryDiscipline" or code.startswith("eppRegistryDiscipline.")
    ):
        return "discipline"
    if row.practice_id is not None:
        if code == "10":
            return "research"
        if code == "eppRegistryPractice" or code.startswith("eppRegistryPractice."):
            return "practice"
    if row.attestation_id is not None and (
        code == "eppRegistryAttestation" or code.startswith("eppRegistryAttestation.")
    ):
        return "attestation"
    raise CurriculumSourceUnavailable("Категория элемента или связь с реестром не подтверждена")


def _offering_key(parts: list[_Part]) -> CurriculumOfferingKey | None:
    keys = {(p.row.registry_guid, p.row.part_guid, p.row.period_guid) for p in parts}
    if len(keys) != 1:
        return None
    registry, part, period = keys.pop()
    if not registry or not part or not period:
        return None
    try:
        return CurriculumOfferingKey(registry_id=UUID(registry), part_id=UUID(part), period_id=UUID(period))
    except ValueError:
        return None


def _make_item(parts: list[_Part]) -> CurriculumItemSnapshot:
    first = parts[0]
    row = first.row
    identity = (row.registry_id, row.title, first.kind, first.elective_group, first.elective_option)
    if (
        row.registry_id is None
        or row.title is None
        or any(
            (part.row.registry_id, part.row.title, part.kind, part.elective_group, part.elective_option)
            != identity
            for part in parts
        )
    ):
        raise CurriculumSourceUnavailable("Строки элемента плана расходятся")
    catalogue = first.kind in {"discipline", "facultative"}
    return CurriculumItemSnapshot(
        source_item_id=str(row.item_guid),
        kind=first.kind,
        discipline_id=str(row.registry_id) if catalogue else None,
        offering_key=_offering_key(parts) if catalogue else None,
        source_registry_id=None if catalogue else str(row.registry_id),
        title=row.title,
        hours=sum(part.load[0] for part in parts) // 100,
        credits=(Decimal(sum(part.load[1] for part in parts)) / 100).quantize(Decimal("0.01")),
        elective_group=first.elective_group,
        elective_option=first.elective_option,
    )


class _PlanStructure:
    def __init__(self, rows: list[_PlanRow], rules: NativeCurriculumRules) -> None:
        self.parts: dict[UUID, list[_Part]] = defaultdict(list)
        self.elective_rules: dict[str, ElectiveRule] = {}
        self._approved = rules.elective_group_ids
        self._children: dict[tuple[int, int], list[_PlanRow]] = defaultdict(list)
        indexed = {(row.term_number, row.row_id): row for row in rows}
        if len(indexed) != len(rows):
            raise CurriculumSourceUnavailable("Распределение строк по семестрам неоднозначно")
        self.roots = []
        self.visited: set[int] = set()
        self._registry_slots: set[tuple[int, str | None, str | None, int | None]] = set()
        for row in rows:
            if row.parent_is_group:
                parent = indexed.get((row.term_number, row.parent_id)) if row.parent_id is not None else None
                if parent is None or not parent.is_group:
                    raise CurriculumSourceUnavailable("В семестре отсутствует группа элемента плана")
                self._children[(row.term_number, parent.row_id)].append(row)
            else:
                self.roots.append(row)

    def visit(
        self, row: _PlanRow, elective_group: str | None = None, elective_option: str | None = None
    ) -> _Load:
        if row.term_row_id in self.visited:
            raise CurriculumSourceUnavailable("Иерархия элементов учебного плана неоднозначна")
        self.visited.add(row.term_row_id)
        if not row.is_group:
            return self._visit_item(row, elective_group, elective_option)
        children = self._children[(row.term_number, row.row_id)]
        size = row.group_size
        if size is None or not 1 <= size <= len(children):
            raise CurriculumSourceUnavailable("Размер группы элементов плана не подтверждён")
        if row.item_guid in self._approved:
            if elective_group is not None or size == len(children):
                raise CurriculumSourceUnavailable("Иерархия вариантов элективов не подтверждена")
            group_key = str(row.item_guid)
            rule = ElectiveRule(minimum=size, maximum=size)
            if group_key in self.elective_rules:
                raise CurriculumSourceUnavailable("Группа выбора распределена по нескольким семестрам")
            self.elective_rules[group_key] = rule
            loads = {
                self.visit(child, group_key, str(child.item_guid) if child.is_group else None)
                for child in children
            }
            if len(loads) != 1:
                raise CurriculumSourceUnavailable(
                    "Состав нагрузок вариантов не совпадает с утверждённым планом"
                )
            hours, labor = loads.pop()
            expected = (size * hours, size * labor)
        else:
            if size != len(children):
                raise CurriculumSourceUnavailable("Группа выбора отсутствует в подтверждённых правилах")
            parts = [self.visit(child, elective_group, elective_option) for child in children]
            expected = (sum(hours for hours, _ in parts), sum(labor for _, labor in parts))
        if _load(row) != expected:
            raise CurriculumSourceUnavailable("Нагрузка группы не совпадает с нагрузкой её состава")
        return expected

    def _visit_item(self, row: _PlanRow, elective_group: str | None, elective_option: str | None) -> _Load:
        kind = _item_kind(row)
        if (row.selected_by_student is not False and elective_group is None) or (
            elective_group is not None and kind != "discipline"
        ):
            raise CurriculumSourceUnavailable("Связь дисциплины с вариантом выбора не подтверждена")
        slot = (row.term_number, elective_group, elective_option, row.registry_id)
        if slot in self._registry_slots:
            raise CurriculumSourceUnavailable("Одна нагрузка повторяется в семестре или варианте")
        self._registry_slots.add(slot)
        load = _load(row, empty_facultative=kind == "facultative")
        self.parts[row.item_guid].append(_Part(row, kind, load, elective_group, elective_option))
        return (0, 0) if kind == "facultative" else load


def _snapshot(
    student_id: UUID,
    program_id: UUID,
    rules: NativeCurriculumRules,
    assignment: _Assignment,
    rows: list[_PlanRow],
    *,
    shared: bool,
) -> CurriculumSnapshot:
    if not rows or len(rows) > 1000 or len({row.term_row_id for row in rows}) != len(rows):
        raise CurriculumSourceUnavailable("Строки плана отсутствуют, неоднозначны или превышают лимит")
    structure = _PlanStructure(rows, rules)
    totals = [structure.visit(root) for root in structure.roots]
    if len(structure.visited) != len(rows) or set(structure.elective_rules) != {
        str(group_id) for group_id in rules.elective_group_ids
    }:
        raise CurriculumSourceUnavailable("Полный состав плана не подтверждён")
    if {
        part.row.term_number
        for rows in structure.parts.values()
        for part in rows
        if part.kind != "facultative"
    } != set(rules.term_numbers):
        raise CurriculumSourceUnavailable("По части семестров нет подтверждённой учебной нагрузки")
    items = [_make_item(structure.parts[key]) for key in sorted(structure.parts)]
    hours = sum(hours for hours, _ in totals) // 100
    credits = Decimal(sum(labor for _, labor in totals)) / 100
    if rules.expected_hours is None and (
        shared or any(item.kind != "discipline" for item in items) or structure.elective_rules
    ):
        raise CurriculumSourceUnavailable("Для расширенного плана не задан утверждённый объём семестров")
    if (
        hours > rules.max_hours
        or credits > rules.max_credits
        or (
            rules.expected_hours is not None
            and (hours, credits) != (rules.expected_hours, rules.expected_credits)
        )
    ):
        raise CurriculumSourceUnavailable("Нагрузка плана не совпадает с утверждённым объёмом или пределом")
    snapshot = CurriculumSnapshot(
        student_id=student_id,
        program_id=program_id,
        year=rules.year,
        source_plan_id=str(assignment.plan_guid),
        source_revision="pending",
        source_updated_at=assignment.observed_at,
        max_hours=rules.max_hours,
        max_credits=rules.max_credits.quantize(Decimal("0.01")),
        elective_rules=structure.elective_rules,
        electives_open_at=rules.electives_open_at,
        electives_close_at=rules.electives_close_at,
        items=items,
    )
    content = snapshot.model_dump(mode="json", exclude={"source_revision", "source_updated_at"})
    content["source_version_id"] = str(assignment.version_guid)
    stable_payload = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    snapshot.source_revision = f"tandem-native:{sha256(stable_payload.encode()).hexdigest()}"
    return snapshot


class NativeTandemCurriculumSource:
    """Сборка ИУП без внешнего представления из проверенных блоков версии."""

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
                assigned = await source.fetch(ASSIGNMENTS, str(student_id))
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
                program_id = self._rules.program_id
                if self._rules.source_program_id is not None:
                    program = await source.fetch(PROGRAM, assignment.id)
                    if len(program) != 1 or UUID(program[0]["guid_p"]) != self._rules.source_program_id:
                        raise CurriculumSourceUnavailable(
                            "Карточка образовательной программы не подтверждена"
                        )
                    program_id = program_id or self._rules.source_program_id
                if program_id is None:
                    raise CurriculumSourceUnavailable("Нет подтверждённой привязки образовательной программы")
                if self._rules.standard_without_credit_transfers:
                    transfer = await source.fetch(CREDIT_TRANSFERS, assignment.id, year)
                    if transfer[0]["has_transfer"]:
                        raise CurriculumSourceUnavailable(
                            "Обнаружена операция переноса; для годового объёма нужна сверка зачёта"
                        )
                periods = await source.fetch(
                    PERIODS, assignment.id, year, assignment.regular_block_id, assignment.customeduplan_id
                )
                term_numbers = self._rules.term_numbers
                if (
                    len(periods) != len(term_numbers)
                    or {period["term_number"] for period in periods} != set(term_numbers)
                    or any(period["block_id"] != assignment.block_id for period in periods)
                ):
                    raise CurriculumSourceUnavailable(
                        "Рабочие планы учебного года не подтверждают набор семестров"
                    )
                if any(period["has_unmatched"] for period in periods):
                    raise CurriculumSourceUnavailable(
                        "Строка рабочего плана не сопоставлена с нагрузкой блока на этот семестр"
                    )
                regular_terms = [period["term_number"] for period in periods if period["uses_regular_block"]]
                rows = await source.fetch(
                    PLAN_ROWS,
                    assignment.block_id,
                    assignment.customeduplan_id,
                    term_numbers,
                    assignment.regular_block_id if regular_terms else None,
                    regular_terms,
                    [period["workplan_id"] for period in periods],
                    [period["year_id"] for period in periods],
                    [period["term_id"] for period in periods],
                    assignment.student_id,
                )
                return _snapshot(
                    student_id,
                    program_id,
                    self._rules,
                    assignment,
                    [_PlanRow.model_validate(row) for row in rows],
                    shared=bool(regular_terms),
                )
        except ValidationError as exc:
            raise CurriculumSourceUnavailable(
                "Данные плана выходят за пределы подтверждённого контракта"
            ) from exc
        except (OSError, TimeoutError, ValueError, asyncpg.PostgresError) as exc:
            raise CurriculumSourceUnavailable("Источник учебных планов недоступен") from exc
