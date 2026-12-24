"""Атомарная замена нагрузки и согласованное чтение по назначениям."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import String, Uuid, any_, delete, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.courses import DisciplineOffering
from app.models.journal import Offering
from app.models.workload import WorkloadFact, WorkloadPlan, WorkloadSnapshot
from app.schemas.workload import WorkloadDetails, WorkloadQuery


@dataclass(frozen=True)
class WorkloadOffering:
    """Неизменяемые поля назначения, от которых зависят план и факт."""

    id: UUID
    curriculum_unit_id: UUID
    group_id: str
    part_id: UUID
    registry_id: UUID
    binding_revision: int
    period_id: UUID


async def _lock(session: AsyncSession, key: str) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def _offerings(
    session: AsyncSession,
    teacher_id: UUID,
    periods: tuple[UUID, ...],
    *,
    lock: bool,
    offering_id: UUID | None = None,
) -> tuple[WorkloadOffering, ...]:
    query = (
        select(
            Offering.id,
            Offering.curriculum_unit_id,
            Offering.group_id,
            DisciplineOffering.part_id,
            DisciplineOffering.registry_id,
            DisciplineOffering.binding_revision,
            Offering.period_id,
        )
        .join(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
        .where(
            Offering.teacher_id == teacher_id,
            DisciplineOffering.active.is_(True),
        )
        .order_by(Offering.id)
    )
    if periods:
        query = query.where(Offering.period_id.in_(periods))
    if offering_id is not None:
        query = query.where(Offering.id == offering_id)
    if lock:
        query = query.with_for_update(of=Offering)
    return tuple(WorkloadOffering(*row) for row in await session.execute(query))


async def workload_scope(session: AsyncSession, query: WorkloadQuery) -> tuple[WorkloadOffering, ...]:
    """Получить состав разрешаемой выборки без чтения часов и выплат."""
    active = await _offerings(
        session,
        query.teacher_id,
        (query.period_id,) if query.period_id else (),
        lock=False,
        offering_id=query.offering_id,
    )
    if not active or query.period_id:
        return active
    assert query.date_from and query.date_to
    # Границы едины для всех преподавателей периода. Пока ни один снимок
    # их не подтвердил, исключать такое назначение из проверки прав нельзя.
    known = await session.execute(
        select(WorkloadSnapshot.period_id, WorkloadSnapshot.date_from, WorkloadSnapshot.date_to)
        .where(WorkloadSnapshot.period_id.in_({row.period_id for row in active}))
        .distinct()
    )
    outside = {period_id for period_id, start, end in known if start > query.date_to or end < query.date_from}
    # Для пустого окна проверяем все назначения, чтобы сам факт отсутствия
    # данных не позволял получить ответ в чужой области.
    return tuple(row for row in active if row.period_id not in outside) or active


async def start_workload_sync(
    session: AsyncSession, teacher_id: UUID, period_id: UUID
) -> tuple[WorkloadOffering, ...]:
    """Упорядочить импорты нагрузки одной области, не блокируя журнал и загрузку дисциплин."""
    await _lock(session, f"lks.workload:{teacher_id}:{period_id}")
    return await _offerings(session, teacher_id, (period_id,), lock=False)


async def _publish_items(session: AsyncSession, snapshots: list[WorkloadSnapshot], source: str) -> None:
    first = snapshots[0]
    rows: dict[int, dict[str, object]] = {}
    for snapshot in snapshots:
        details = WorkloadDetails.model_validate(snapshot.details)
        for item_id, amount in details.items.items():
            link = details.links[item_id]
            rate = details.rates[link.assignment]
            row: dict[str, object] = {
                "source": source,
                "external_id": str(item_id),
                "teacher_id": first.teacher_id,
                "period_id": first.period_id,
                "discipline_offering_id": snapshot.offering_id,
                "hours_plan": Decimal(amount) / 100,
                "work_type": link.work_type,
                "rate": rate.staff_rate,
                "extras": {
                    str(key): details.supplements[key].model_dump(mode="json") for key in link.payments
                },
            }
            if item_id in rows:
                row["discipline_offering_id"] = rows[item_id]["discipline_offering_id"] = None
                if row != rows[item_id]:
                    raise ApiError(503, "workload_ambiguous", "Строки общего потока расходятся")
            rows[item_id] = row

    scope = (WorkloadPlan.teacher_id == first.teacher_id) & (WorkloadPlan.period_id == first.period_id)
    existing = literal([str(key) for key in rows], type_=ARRAY(String()))
    await session.execute(
        delete(WorkloadPlan).where(
            scope, WorkloadPlan.source == source, ~(WorkloadPlan.external_id == any_(existing))
        )
    )
    if rows:
        table = WorkloadPlan.__table__
        create = insert(WorkloadPlan)
        upsert = create.on_conflict_do_update(
            constraint="uq_workload_plan_source",
            set_={
                column.name: create.excluded[column.name]
                for column in table.columns
                if column.name not in {"id", "source", "external_id"}
            },
        )
        await session.execute(upsert, [rows[key] for key in sorted(rows)])


async def replace_workload(
    session: AsyncSession,
    expected: tuple[WorkloadOffering, ...],
    plans: list[WorkloadSnapshot],
    facts: list[WorkloadFact],
    *,
    source: str = "tandem",
) -> None:
    """Заменить полную область, включая удалённые и перенесённые занятия."""
    first = plans[0]
    # Ждать импорт каталога и согласование границ нужно до блокировки строк журнала.
    await _lock(session, f"lks.courses:{first.teacher_id}:{first.period_id}")
    await _lock(session, f"lks.workload.period:{first.period_id}")
    current = await _offerings(session, first.teacher_id, (first.period_id,), lock=True)
    if current != expected:
        raise ApiError(409, "workload_offerings_changed", "Изменились назначения. Повторите синхронизацию")
    mismatch = (
        select(WorkloadSnapshot.offering_id)
        .where(
            WorkloadSnapshot.period_id == first.period_id,
            (WorkloadSnapshot.date_from != first.date_from) | (WorkloadSnapshot.date_to != first.date_to),
        )
        .limit(1)
    )
    if await session.scalar(mismatch) is not None:
        raise ApiError(409, "workload_period_conflict", "Границы периода не совпадают с опубликованными")
    keys = literal([plan.offering_id for plan in plans], type_=ARRAY(Uuid()))
    # Замещаем весь снимок области, включая снятые назначения. Если назначение
    # сменило владельца, убираем и прежнюю строку с тем же первичным ключом.
    scope = (WorkloadSnapshot.teacher_id == first.teacher_id) & (
        WorkloadSnapshot.period_id == first.period_id
    )
    await session.execute(
        delete(WorkloadSnapshot).where(scope | (WorkloadSnapshot.offering_id == any_(keys)))
    )
    await _publish_items(session, plans, source)
    session.add_all(plans)
    await session.flush()
    session.add_all(facts)
    await session.flush()


def _outdated() -> ApiError:
    return ApiError(503, "workload_outdated", "Требуется синхронизация нагрузки по актуальным назначениям")


async def _check_plan_items(
    session: AsyncSession,
    teacher_id: UUID,
    rows: list[tuple[WorkloadSnapshot, WorkloadDetails, list[WorkloadFact]]],
) -> None:
    # Проверяем только ключи разрешённых назначений. При одновременной публикации
    # нельзя смешивать часы новой строки с кадровыми данными старой проекции.
    expected: dict[tuple[str, str], tuple[UUID, Decimal, str]] = {}
    for snapshot, details, _ in rows:
        for key, amount in details.items.items():
            link = details.links.get(key)
            item = (snapshot.period_id, Decimal(amount) / 100, link.work_type if link else "unspecified")
            if expected.setdefault((details.source, str(key)), item) != item:
                raise _outdated()
    if not expected:
        return
    external_ids = literal([key for _, key in expected], type_=ARRAY(String()))
    records = await session.execute(
        select(
            WorkloadPlan.source,
            WorkloadPlan.external_id,
            WorkloadPlan.period_id,
            WorkloadPlan.hours_plan,
            WorkloadPlan.work_type,
        ).where(
            WorkloadPlan.teacher_id == teacher_id,
            WorkloadPlan.period_id.in_({snapshot.period_id for snapshot, _, _ in rows}),
            WorkloadPlan.external_id == any_(external_ids),
        )
    )
    for source, external, period, hours, kind in records:
        if expected.get((source, external)) == (period, hours, kind):
            expected.pop((source, external))
    if expected:
        raise _outdated()


async def load_workload(
    session: AsyncSession, query: WorkloadQuery, expected: tuple[WorkloadOffering, ...]
) -> list[tuple[WorkloadSnapshot, WorkloadDetails, list[WorkloadFact]]]:
    """Прочитать проекцию и факт, сверить позиции и исключить устаревшие привязки."""
    stmt = (
        select(
            Offering,
            WorkloadSnapshot,
            WorkloadFact,
            DisciplineOffering.part_id,
            DisciplineOffering.registry_id,
            DisciplineOffering.binding_revision,
        )
        .outerjoin(WorkloadSnapshot, WorkloadSnapshot.offering_id == Offering.id)
        .outerjoin(WorkloadFact, WorkloadFact.offering_id == Offering.id)
        .join(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
        .where(
            Offering.teacher_id == query.teacher_id,
            Offering.period_id.in_({row.period_id for row in expected}),
            DisciplineOffering.active.is_(True),
        )
        .order_by(Offering.id, WorkloadFact.event_id)
        .execution_options(populate_existing=True)
    )
    if query.offering_id is not None:
        stmt = stmt.where(Offering.id == query.offering_id)
    result: dict[UUID, tuple[WorkloadSnapshot, list[WorkloadFact]]] = {}
    rows = (await session.execute(stmt)).all()
    actual = dict.fromkeys(
        WorkloadOffering(
            offering.id,
            offering.curriculum_unit_id,
            offering.group_id,
            part,
            registry,
            revision,
            offering.period_id,
        )
        for offering, _, _, part, registry, revision in rows
    )
    if tuple(actual) != expected or (
        query.period_id is None and await workload_scope(session, query) != expected
    ):
        raise ApiError(403, "insufficient_scope", "Нет доступа к учебной нагрузке")
    for offering, plan, fact, part, registry, revision in rows:
        if (
            plan is None
            or plan.teacher_id != offering.teacher_id
            or plan.period_id != offering.period_id
            or (
                fact is not None
                and (fact.teacher_id != offering.teacher_id or fact.period_id != offering.period_id)
            )
            or plan.curriculum_unit_id != offering.curriculum_unit_id
            or plan.group_id != offering.group_id
            or plan.binding_revision != revision
            or not isinstance(plan.details, dict)
            or plan.details.get("part") != str(part)
            or plan.details.get("registry") != str(registry)
        ):
            raise _outdated()
        _, events = result.setdefault(offering.id, (plan, []))
        if fact is not None:
            events.append(fact)
    try:
        published = [
            (plan, WorkloadDetails.model_validate(plan.details), facts) for plan, facts in result.values()
        ]
    except ValidationError:
        raise _outdated() from None
    for _, details, _ in published:
        if (details.links and details.links.keys() != details.items.keys()) or any(
            link.assignment not in details.rates or not set(link.payments).issubset(details.supplements)
            for link in details.links.values()
        ):
            raise _outdated()
    await _check_plan_items(session, query.teacher_id, published)
    return published
