"""Подтверждение назначения преподавателя независимо от других оснований доступа."""

from uuid import UUID

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.courses import DisciplineOffering
from app.models.journal import Offering


def active_assignment() -> ColumnElement[bool]:
    """Исключить снятые назначения, сохранив прежние записи без проекции."""
    return (
        ~select(1)
        .where(
            DisciplineOffering.offering_id == Offering.id,
            DisciplineOffering.active.is_(False),
        )
        .correlate(Offering)
        .exists()
    )


def teaches(teacher_id: UUID) -> ColumnElement[bool]:
    """Ограничить только преподавательскую ветвь серверной области."""
    return and_(Offering.teacher_id == teacher_id, active_assignment())


async def assignment_is_active(session: AsyncSession, offering_id: UUID) -> bool:
    """Проверить текущую привязку отдельным запросом после ожидания блокировки журнала."""
    active = await session.scalar(
        select(DisciplineOffering.active).where(DisciplineOffering.offering_id == offering_id)
    )
    return active is not False
