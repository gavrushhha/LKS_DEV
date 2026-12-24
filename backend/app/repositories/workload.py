"""Атомарная замена нагрузки и согласованное чтение по назначениям."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.journal import Offering
from app.models.workload import WorkloadFact, WorkloadPlan
from app.schemas.workload import WorkloadQuery


async def lock_offerings(session: AsyncSession, teacher_id: UUID, period_id: UUID) -> Sequence[Offering]:
    """Сериализовать синхронизации одного преподавателя в учебном периоде."""
    query = (
        select(Offering)
        .where(Offering.teacher_id == teacher_id, Offering.period_id == period_id)
        .order_by(Offering.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(query)).all()


async def replace_workload(
    session: AsyncSession,
    plans: list[WorkloadPlan],
    facts: list[WorkloadFact],
) -> None:
    """Заменить полную область, включая удалённые и перенесённые занятия."""
    keys = [plan.offering_id for plan in plans]
    await session.execute(delete(WorkloadPlan).where(WorkloadPlan.offering_id.in_(keys)))
    session.add_all(plans)
    await session.flush()
    session.add_all(facts)
    await session.flush()


async def load_workload(
    session: AsyncSession, query: WorkloadQuery
) -> list[tuple[WorkloadPlan, list[WorkloadFact]]]:
    """Прочитать обе части одним запросом, исключив выдачу устаревших привязок."""
    stmt = (
        select(Offering, WorkloadPlan, WorkloadFact)
        .outerjoin(WorkloadPlan, WorkloadPlan.offering_id == Offering.id)
        .outerjoin(WorkloadFact, WorkloadFact.offering_id == Offering.id)
        .where(Offering.teacher_id == query.teacher_id, Offering.period_id == query.period_id)
        .order_by(Offering.id, WorkloadFact.event_id)
        .execution_options(populate_existing=True)
    )
    if query.offering_id is not None:
        stmt = stmt.where(Offering.id == query.offering_id)
    result: dict[UUID, tuple[WorkloadPlan, list[WorkloadFact]]] = {}
    for offering, plan, fact in await session.execute(stmt):
        if (
            plan is None
            or plan.teacher_id != offering.teacher_id
            or plan.period_id != offering.period_id
            or plan.curriculum_unit_id != offering.curriculum_unit_id
            or plan.group_id != offering.group_id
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
