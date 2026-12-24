"""Атомарная замена нагрузки и согласованное чтение по назначениям."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Boolean, Uuid, column, delete, literal, select, table, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.journal import Offering
from app.models.workload import WorkloadFact, WorkloadPlan
from app.schemas.workload import WorkloadQuery

# Снимок работает и до установки расширения дисциплин. Его отсутствие не меняет ключ журнала.
_courses = table(
    "discipline_offering",
    column("offering_id", Uuid),
    column("part_id", Uuid),
    column("registry_id", Uuid),
    column("active", Boolean),
    schema="app",
)


async def _has_courses(session: AsyncSession) -> bool:
    return bool(await session.scalar(text("SELECT to_regclass('app.discipline_offering') IS NOT NULL")))


@dataclass(frozen=True)
class WorkloadOffering:
    """Неизменяемые поля назначения, от которых зависят план и факт."""

    id: UUID
    curriculum_unit_id: UUID
    group_id: str
    part_id: UUID | None
    registry_id: UUID | None


async def _lock(session: AsyncSession, key: str) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def _offerings(
    session: AsyncSession, teacher_id: UUID, period_id: UUID, *, lock: bool
) -> tuple[WorkloadOffering, ...]:
    courses = await _has_courses(session)
    query = (
        select(
            Offering.id,
            Offering.curriculum_unit_id,
            Offering.group_id,
            _courses.c.part_id if courses else literal(None, Uuid),
            _courses.c.registry_id if courses else literal(None, Uuid),
        )
        .where(Offering.teacher_id == teacher_id, Offering.period_id == period_id)
        .order_by(Offering.id)
    )
    if courses:
        query = query.outerjoin(_courses, _courses.c.offering_id == Offering.id).where(
            _courses.c.active.is_not(False)
        )
    if lock:
        query = query.with_for_update(of=Offering)
    return tuple(WorkloadOffering(*row) for row in await session.execute(query))


async def start_workload_sync(
    session: AsyncSession, teacher_id: UUID, period_id: UUID
) -> tuple[WorkloadOffering, ...]:
    """Упорядочить импорты нагрузки одной области, не блокируя журнал и загрузку дисциплин."""
    await _lock(session, f"lks.workload:{teacher_id}:{period_id}")
    return await _offerings(session, teacher_id, period_id, lock=False)


async def replace_workload(
    session: AsyncSession,
    expected: tuple[WorkloadOffering, ...],
    plans: list[WorkloadPlan],
    facts: list[WorkloadFact],
) -> None:
    """Заменить полную область, включая удалённые и перенесённые занятия."""
    first = plans[0]
    # Ждать импорт каталога и согласование границ нужно до блокировки строк журнала.
    await _lock(session, f"lks.courses:{first.teacher_id}:{first.period_id}")
    await _lock(session, f"lks.workload.period:{first.period_id}")
    current = await _offerings(session, first.teacher_id, first.period_id, lock=True)
    if current != expected:
        raise ApiError(409, "workload_offerings_changed", "Изменились назначения. Повторите синхронизацию")
    mismatch = (
        select(WorkloadPlan.offering_id)
        .where(
            WorkloadPlan.period_id == first.period_id,
            (WorkloadPlan.date_from != first.date_from) | (WorkloadPlan.date_to != first.date_to),
        )
        .limit(1)
    )
    if await session.scalar(mismatch) is not None:
        raise ApiError(409, "workload_period_conflict", "Границы периода не совпадают с опубликованными")
    keys = [plan.offering_id for plan in plans]
    # Замещаем весь снимок области, включая снятые назначения. Если назначение
    # сменило владельца, убираем и прежнюю строку с тем же первичным ключом.
    scope = (WorkloadPlan.teacher_id == first.teacher_id) & (WorkloadPlan.period_id == first.period_id)
    await session.execute(delete(WorkloadPlan).where(scope | WorkloadPlan.offering_id.in_(keys)))
    session.add_all(plans)
    await session.flush()
    session.add_all(facts)
    await session.flush()


async def load_workload(
    session: AsyncSession, query: WorkloadQuery
) -> list[tuple[WorkloadPlan, list[WorkloadFact]]]:
    """Прочитать обе части одним запросом, исключив выдачу устаревших привязок."""
    courses = await _has_courses(session)
    stmt = (
        select(
            Offering,
            WorkloadPlan,
            WorkloadFact,
            _courses.c.part_id if courses else literal(None, Uuid),
            _courses.c.registry_id if courses else literal(None, Uuid),
        )
        .outerjoin(WorkloadPlan, WorkloadPlan.offering_id == Offering.id)
        .outerjoin(WorkloadFact, WorkloadFact.offering_id == Offering.id)
        .where(Offering.teacher_id == query.teacher_id, Offering.period_id == query.period_id)
        .order_by(Offering.id, WorkloadFact.event_id)
        .execution_options(populate_existing=True)
    )
    if courses:
        stmt = stmt.outerjoin(_courses, _courses.c.offering_id == Offering.id).where(
            _courses.c.active.is_not(False)
        )
    if query.offering_id is not None:
        stmt = stmt.where(Offering.id == query.offering_id)
    result: dict[UUID, tuple[WorkloadPlan, list[WorkloadFact]]] = {}
    for offering, plan, fact, part, registry in await session.execute(stmt):
        if (
            plan is None
            or plan.teacher_id != offering.teacher_id
            or plan.period_id != offering.period_id
            or plan.curriculum_unit_id != offering.curriculum_unit_id
            or plan.group_id != offering.group_id
            or (part is not None and plan.details.get("part") != str(part))
            or (registry is not None and plan.details.get("registry") != str(registry))
        ):
            raise ApiError(
                503, "workload_outdated", "Требуется синхронизация нагрузки по актуальным назначениям"
            )
        _, events = result.setdefault(offering.id, (plan, []))
        if fact is not None:
            events.append(fact)
    if not result:
        raise ApiError(404, "workload_not_found", "Не найдены реализации дисциплин за период")
    return list(result.values())
