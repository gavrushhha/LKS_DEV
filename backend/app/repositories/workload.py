"""Атомарная замена нагрузки и согласованное чтение по назначениям."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Uuid, any_, delete, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.courses import DisciplineOffering
from app.models.journal import Offering
from app.models.workload import WorkloadFact, WorkloadPlan
from app.schemas.workload import WorkloadQuery


@dataclass(frozen=True)
class WorkloadOffering:
    """Неизменяемые поля назначения, от которых зависят план и факт."""

    id: UUID
    curriculum_unit_id: UUID
    group_id: str
    part_id: UUID
    registry_id: UUID
    binding_revision: int


async def _lock(session: AsyncSession, key: str) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def _offerings(
    session: AsyncSession, teacher_id: UUID, period_id: UUID, *, lock: bool, offering_id: UUID | None = None
) -> tuple[WorkloadOffering, ...]:
    query = (
        select(
            Offering.id,
            Offering.curriculum_unit_id,
            Offering.group_id,
            DisciplineOffering.part_id,
            DisciplineOffering.registry_id,
            DisciplineOffering.binding_revision,
        )
        .join(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
        .where(
            Offering.teacher_id == teacher_id,
            Offering.period_id == period_id,
            DisciplineOffering.active.is_(True),
        )
        .order_by(Offering.id)
    )
    if offering_id is not None:
        query = query.where(Offering.id == offering_id)
    if lock:
        query = query.with_for_update(of=Offering)
    return tuple(WorkloadOffering(*row) for row in await session.execute(query))


async def workload_scope(session: AsyncSession, query: WorkloadQuery) -> tuple[WorkloadOffering, ...]:
    """Получить состав разрешаемой выборки без чтения часов и выплат."""
    return await _offerings(
        session, query.teacher_id, query.period_id, lock=False, offering_id=query.offering_id
    )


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
    keys = literal([plan.offering_id for plan in plans], type_=ARRAY(Uuid()))
    # Замещаем весь снимок области, включая снятые назначения. Если назначение
    # сменило владельца, убираем и прежнюю строку с тем же первичным ключом.
    scope = (WorkloadPlan.teacher_id == first.teacher_id) & (WorkloadPlan.period_id == first.period_id)
    await session.execute(delete(WorkloadPlan).where(scope | (WorkloadPlan.offering_id == any_(keys))))
    session.add_all(plans)
    await session.flush()
    session.add_all(facts)
    await session.flush()


async def load_workload(
    session: AsyncSession, query: WorkloadQuery, expected: tuple[WorkloadOffering, ...]
) -> list[tuple[WorkloadPlan, list[WorkloadFact]]]:
    """Прочитать обе части одним запросом, исключив выдачу устаревших привязок."""
    stmt = (
        select(
            Offering,
            WorkloadPlan,
            WorkloadFact,
            DisciplineOffering.part_id,
            DisciplineOffering.registry_id,
            DisciplineOffering.binding_revision,
        )
        .outerjoin(WorkloadPlan, WorkloadPlan.offering_id == Offering.id)
        .outerjoin(WorkloadFact, WorkloadFact.offering_id == Offering.id)
        .join(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
        .where(
            Offering.teacher_id == query.teacher_id,
            Offering.period_id == query.period_id,
            DisciplineOffering.active.is_(True),
        )
        .order_by(Offering.id, WorkloadFact.event_id)
        .execution_options(populate_existing=True)
    )
    if query.offering_id is not None:
        stmt = stmt.where(Offering.id == query.offering_id)
    result: dict[UUID, tuple[WorkloadPlan, list[WorkloadFact]]] = {}
    rows = (await session.execute(stmt)).all()
    actual = dict.fromkeys(
        WorkloadOffering(
            offering.id, offering.curriculum_unit_id, offering.group_id, part, registry, revision
        )
        for offering, _, _, part, registry, revision in rows
    )
    if tuple(actual) != expected:
        raise ApiError(403, "insufficient_scope", "Нет доступа к учебной нагрузке")
    for offering, plan, fact, part, registry, revision in rows:
        if (
            plan is None
            or plan.teacher_id != offering.teacher_id
            or plan.period_id != offering.period_id
            or plan.curriculum_unit_id != offering.curriculum_unit_id
            or plan.group_id != offering.group_id
            or plan.binding_revision != revision
            or plan.details.get("part") != str(part)
            or plan.details.get("registry") != str(registry)
        ):
            raise ApiError(
                503, "workload_outdated", "Требуется синхронизация нагрузки по актуальным назначениям"
            )
        _, events = result.setdefault(offering.id, (plan, []))
        if fact is not None:
            events.append(fact)
    return list(result.values())
