"""Загрузка и обновление подтверждённого учебного плана."""

from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import CURRICULUM_PLAN_IMPORTED, CURRICULUM_PLAN_REFRESHED
from app.models.curriculum import IndividualPlan, PlanItem, TopicProgress, TrajectoryAssignment
from app.models.journal import Offering
from app.models.schedule_dictionary import ScheduleDiscipline
from app.repositories.curriculum import (
    match_offerings,
    offering_matches_discipline,
    offering_registry_id,
    plan_items,
    selected_item_ids,
)
from app.repositories.dictionary_read import dictionary_model
from app.schemas.curriculum import (
    CurriculumItemSnapshot,
    CurriculumSnapshot,
    CurriculumSourceKind,
)


async def _check_catalog(session: AsyncSession, snapshot: CurriculumSnapshot) -> dict[str, str | None]:
    discipline_ids = {item.discipline_id for item in snapshot.items if item.discipline_id is not None}
    discipline_guids: dict[str, str | None] = {}
    if discipline_ids:
        discipline = dictionary_model(ScheduleDiscipline, settings.dictionary_db_schema)
        disciplines = await session.execute(
            select(discipline.source_id, discipline.source_guid)
            .where(discipline.source_id.in_(discipline_ids))
            .with_for_update(read=True)
        )
        discipline_guids = {row.source_id: row.source_guid for row in disciplines}
        if discipline_guids.keys() != discipline_ids:
            raise ApiError(
                422, "invalid_curriculum_discipline", "Дисциплина отсутствует в локальном справочнике"
            )
    linked_items = [
        (item.discipline_id, item.offering_id) for item in snapshot.items if item.offering_id is not None
    ]
    if not linked_items:
        return discipline_guids
    offerings = await session.execute(
        select(Offering.id, offering_registry_id()).where(
            Offering.id.in_({offering_id for _, offering_id in linked_items})
        )
    )
    offering_units: dict[UUID, UUID] = {row.id: row.curriculum_unit_id for row in offerings}
    for discipline_id, offering_id in linked_items:
        unit_id = offering_units.get(offering_id)
        if (
            discipline_id is None
            or unit_id is None
            or not offering_matches_discipline(discipline_guids[discipline_id], unit_id)
        ):
            raise ApiError(
                422, "invalid_curriculum_offering", "Связь реализации с дисциплиной не подтверждена"
            )
    return discipline_guids


async def _resolve_offerings(
    session: AsyncSession, snapshot: CurriculumSnapshot, existing: dict[str, PlanItem]
) -> tuple[CurriculumSnapshot, dict[str, UUID]]:
    guids = await _check_catalog(session, snapshot)
    keys = {
        item.source_item_id: (
            item.offering_key.registry_id,
            item.offering_key.part_id,
            item.offering_key.period_id,
        )
        for item in snapshot.items
        if item.offering_key is not None
        and item.discipline_id is not None
        and offering_matches_discipline(guids[item.discipline_id], item.offering_key.registry_id)
    }
    if not keys:
        return snapshot, {}
    retained = {
        k: item.offering_id for k, item in existing.items() if k in keys and item.offering_id is not None
    }
    links = await match_offerings(session, snapshot.student_id, keys, retained)
    # Новая реализация изменила бы область уже созданной траектории.
    pending = {existing[k].id: k for k in existing.keys() & links.keys() if existing[k].offering_id is None}
    if pending:
        assigned = await session.scalars(
            select(TrajectoryAssignment.plan_item_id).where(
                TrajectoryAssignment.plan_item_id.in_(list(pending))
            )
        )
        for item_id in assigned:
            links.pop(pending[item_id], None)
    items = [
        item.model_copy(update={"offering_id": links[item.source_item_id], "offering_key": None})
        if item.source_item_id in links
        else item
        for item in snapshot.items
    ]
    return snapshot.model_copy(update={"items": items}), links


def _apply_header(plan: IndividualPlan, snapshot: CurriculumSnapshot) -> None:
    plan.source_revision = snapshot.source_revision
    plan.source_updated_at = snapshot.source_updated_at
    plan.max_hours = snapshot.max_hours
    plan.max_credits = snapshot.max_credits
    plan.electives_open_at = snapshot.electives_open_at
    plan.electives_close_at = snapshot.electives_close_at
    plan.elective_rules = {key: rule.model_dump() for key, rule in snapshot.elective_rules.items()}
    plan.updated_at = datetime.now(UTC)


async def import_confirmed_plan(
    session: AsyncSession, snapshot: CurriculumSnapshot, *, source_kind: CurriculumSourceKind = "view"
) -> UUID:
    """Сохранить новый или совместимый обновлённый снимок ИУП."""
    statement = (
        select(IndividualPlan)
        .where(
            IndividualPlan.student_id == snapshot.student_id,
            IndividualPlan.year == snapshot.year,
            IndividualPlan.retired_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    existing = await session.scalar(statement)
    if existing is not None:
        return await _existing_snapshot(session, existing, snapshot, source_kind)
    resolved, _ = await _resolve_offerings(session, snapshot, {})

    plan = IndividualPlan(
        id=uuid4(),
        student_id=snapshot.student_id,
        program_id=snapshot.program_id,
        year=snapshot.year,
        source_plan_id=snapshot.source_plan_id,
        source_kind=source_kind,
    )
    _apply_header(plan, snapshot)
    try:
        async with session.begin_nested():
            session.add(plan)
            await session.flush()
    except IntegrityError:
        concurrent = await session.scalar(statement)
        if concurrent is None:
            raise
        return await _existing_snapshot(session, concurrent, snapshot, source_kind)

    session.add_all(PlanItem(plan_id=plan.id, **item.model_dump()) for item in resolved.items)
    await publish(session, CURRICULUM_PLAN_IMPORTED, str(plan.id), {"plan_id": str(plan.id)})
    await session.flush()
    return plan.id


def _snapshot_conflict() -> ApiError:
    return ApiError(409, "curriculum_snapshot_conflict", "Снимок несовместим с сохранённым учебным планом")


async def _existing_snapshot(
    session: AsyncSession,
    plan: IndividualPlan,
    snapshot: CurriculumSnapshot,
    source_kind: CurriculumSourceKind,
) -> UUID:
    if (plan.program_id, plan.source_plan_id) != (snapshot.program_id, snapshot.source_plan_id):
        raise _snapshot_conflict()
    if source_kind == "native" and plan.source_kind != "native":
        raise _snapshot_conflict()
    # До блокировки плана другая сессия могла уже заполнить пустую ссылку.
    items = {item.source_item_id: item for item in await plan_items(session, plan.id, refresh=True)}
    snapshot, automatic = await _resolve_offerings(session, snapshot, items)
    incoming = {item.source_item_id: item for item in snapshot.items}
    existing = CurriculumSnapshot.model_validate(
        {
            "student_id": plan.student_id,
            "program_id": plan.program_id,
            "year": plan.year,
            "source_plan_id": plan.source_plan_id,
            "source_revision": plan.source_revision,
            "source_updated_at": plan.source_updated_at,
            "max_hours": plan.max_hours,
            "max_credits": plan.max_credits,
            "electives_open_at": plan.electives_open_at,
            "electives_close_at": plan.electives_close_at,
            "elective_rules": plan.elective_rules,
            "items": [
                CurriculumItemSnapshot.model_validate(item, from_attributes=True) for item in items.values()
            ],
        }
    )
    compared_fields = {"items", "source_updated_at"}
    # Появление закрепления в ЛКС не создаёт новую редакцию того же плана.
    for saved in existing.items:
        if saved.offering_id is None:
            saved.offering_id = automatic.get(saved.source_item_id)
    if existing.model_dump(exclude=compared_fields) == snapshot.model_dump(exclude=compared_fields) and {
        key: item.model_dump() for key, item in incoming.items()
    } == {item.source_item_id: item.model_dump() for item in existing.items}:
        if plan.source_updated_at is None or (
            snapshot.source_updated_at is not None and snapshot.source_updated_at >= plan.source_updated_at
        ):
            for key, offering_id in automatic.items():
                items[key].offering_id = offering_id
        # Подтверждение той же редакции отсекает более ранние конкурирующие наблюдения.
        if snapshot.source_updated_at is not None and (
            plan.source_updated_at is None or snapshot.source_updated_at > plan.source_updated_at
        ):
            plan.source_updated_at = snapshot.source_updated_at
        plan.source_kind = source_kind
        return plan.id
    if (
        plan.source_revision == snapshot.source_revision
        or plan.source_updated_at is None
        or snapshot.source_updated_at is None
        or snapshot.source_updated_at <= plan.source_updated_at
    ):
        raise _snapshot_conflict()
    await _refresh(session, plan, items, incoming, snapshot)
    plan.source_kind = source_kind
    return plan.id


async def _refresh(
    session: AsyncSession,
    plan: IndividualPlan,
    existing: dict[str, PlanItem],
    incoming: dict[str, CurriculumItemSnapshot],
    snapshot: CurriculumSnapshot,
) -> None:
    selected = await selected_item_ids(session, plan.id)
    removed = [item for key, item in existing.items() if key not in incoming]
    _check_updated_workload(existing, incoming, selected, snapshot)
    await _check_retained_links(session, plan, existing, incoming, removed, selected)

    for item in removed:
        await session.delete(item)
    for key, update in incoming.items():
        current = existing.get(key)
        if current is None:
            session.add(PlanItem(plan_id=plan.id, **update.model_dump()))
            continue
        current.title = update.title
        current.hours = update.hours
        current.credits = update.credits
        current.topics = update.topics
        current.earned = update.earned
        current.offering_id = update.offering_id
    _apply_header(plan, snapshot)
    await publish(session, CURRICULUM_PLAN_REFRESHED, str(plan.id), {"plan_id": str(plan.id)})
    await session.flush()


def _check_updated_workload(
    existing: dict[str, PlanItem],
    incoming: dict[str, CurriculumItemSnapshot],
    selected: set[UUID],
    snapshot: CurriculumSnapshot,
) -> None:
    selected_keys = {key for key, item in existing.items() if item.id in selected}
    if not selected_keys <= incoming.keys():
        raise _snapshot_conflict()
    included = [
        item
        for key, item in incoming.items()
        if item.kind != "facultative" and (item.elective_group is None or key in selected_keys)
    ]
    options: dict[str, set[tuple[bool, str]]] = defaultdict(set)
    for item in included:
        if item.elective_group is not None:
            options[item.elective_group].add(
                (item.elective_option is not None, item.elective_option or item.source_item_id)
            )
    if (
        sum(item.hours for item in included) > snapshot.max_hours
        or sum(item.credits for item in included) > snapshot.max_credits
        or any(len(options[group]) > rule.maximum for group, rule in snapshot.elective_rules.items())
    ):
        raise _snapshot_conflict()
    chosen_packages = {
        (item.elective_group, item.elective_option)
        for item in existing.values()
        if item.id in selected and item.elective_option is not None
    }
    if any(
        (item.elective_group, item.elective_option) in chosen_packages and key not in selected_keys
        for key, item in incoming.items()
    ):
        raise _snapshot_conflict()


async def _check_retained_links(
    session: AsyncSession,
    plan: IndividualPlan,
    existing: dict[str, PlanItem],
    incoming: dict[str, CurriculumItemSnapshot],
    removed: list[PlanItem],
    selected: set[UUID],
) -> None:
    if any(item.id in selected or item.earned is True for item in removed):
        raise _snapshot_conflict()
    must_be_unassigned = {item.id for item in removed}
    incoming_by_id = {item.id: incoming[key] for key, item in existing.items() if key in incoming}
    for key in existing.keys() & incoming.keys():
        current, update = existing[key], incoming[key]
        if (
            current.discipline_id,
            current.kind,
            current.source_registry_id,
            current.elective_group,
            current.elective_option,
        ) != (
            update.discipline_id,
            update.kind,
            update.source_registry_id,
            update.elective_group,
            update.elective_option,
        ):
            raise _snapshot_conflict()
        if current.offering_id != update.offering_id:
            if current.offering_id is not None:
                raise _snapshot_conflict()
            must_be_unassigned.add(current.id)
    if must_be_unassigned:
        linked = await session.scalar(
            select(TrajectoryAssignment.id)
            .where(
                TrajectoryAssignment.plan_id == plan.id,
                TrajectoryAssignment.plan_item_id.in_(must_be_unassigned),
            )
            .limit(1)
        )
        if linked is not None:
            raise _snapshot_conflict()
    marks = await session.scalars(
        select(TopicProgress).where(TopicProgress.plan_item_id.in_([item.id for item in existing.values()]))
    )
    for mark in marks:
        proposal = incoming_by_id.get(mark.plan_item_id)
        if proposal is None or mark.topic_id not in proposal.topics:
            raise _snapshot_conflict()
