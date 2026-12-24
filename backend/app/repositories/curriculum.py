"""Выборки и блокировки локального учебного плана."""

from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.courses import DisciplineOffering
from app.models.curriculum import ElectiveChoice, IndividualPlan, PlanItem
from app.models.journal import Offering


def offering_registry_id() -> ColumnElement[UUID]:
    """Сопоставить исторический GUID части с реестром только по подтверждённой привязке."""
    registry = (
        select(DisciplineOffering.registry_id)
        .where(
            DisciplineOffering.offering_id == Offering.id,
            DisciplineOffering.part_id == Offering.curriculum_unit_id,
        )
        .correlate(Offering)
        .scalar_subquery()
    )
    return func.coalesce(registry, Offering.curriculum_unit_id).label("curriculum_unit_id")


def offering_matches_discipline(source_guid: str | None, curriculum_unit_id: UUID) -> bool:
    """Сопоставить GUID дисциплины с учебной единицей реализации."""
    return source_guid is not None and source_guid.lower().replace("-", "") == curriculum_unit_id.hex


async def find_plan_id(session: AsyncSession, student_id: UUID, year: int) -> UUID | None:
    """Найти активный ИУП по владельцу и учебному году."""
    return await session.scalar(
        select(IndividualPlan.id).where(
            IndividualPlan.student_id == student_id,
            IndividualPlan.year == year,
            IndividualPlan.retired_at.is_(None),
        )
    )


async def require_plan(session: AsyncSession, plan_id: UUID, *, write: bool = False) -> IndividualPlan:
    """Получить активный план и удержать блокировку до завершения транзакции."""
    statement = (
        select(IndividualPlan)
        .where(IndividualPlan.id == plan_id, IndividualPlan.retired_at.is_(None))
        .with_for_update(read=not write)
        .execution_options(populate_existing=True)
    )
    plan = await session.scalar(statement)
    if plan is None:
        raise ApiError(404, "curriculum_plan_not_found", "Индивидуальный план не найден")
    return plan


async def require_item(session: AsyncSession, plan_id: UUID, item_id: UUID) -> PlanItem:
    """Получить элемент только из заданного плана."""
    item = await session.scalar(select(PlanItem).where(PlanItem.plan_id == plan_id, PlanItem.id == item_id))
    if item is None:
        raise ApiError(404, "curriculum_item_not_found", "Элемент учебного плана не найден")
    return item


async def plan_items(session: AsyncSession, plan_id: UUID) -> list[PlanItem]:
    """Получить зафиксированные строки плана в стабильном порядке."""
    statement = select(PlanItem).where(PlanItem.plan_id == plan_id).order_by(PlanItem.source_item_id)
    return list(await session.scalars(statement))


async def selected_item_ids(session: AsyncSession, plan_id: UUID) -> set[UUID]:
    """Получить выбранные элективы плана."""
    statement = select(ElectiveChoice.plan_item_id).where(ElectiveChoice.plan_id == plan_id)
    return set(await session.scalars(statement))
