"""Общая защитная граница записи по локальному состоянию ведомости."""

from uuid import UUID

from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import ApiError
from app.domain.rules import statement_is_locked
from app.models.journal import Offering, Statement
from app.models.statement_support import StatementPeriod


def require_writable_statement(status: str | None, *, closed_status: int = 403) -> None:
    """Разрешить None/draft, блокировать фиксацию и отдельно отклонить неизвестное состояние."""
    if not statement_is_locked(status):
        return
    if status not in {"formed", "signed", "closed"}:
        raise ApiError(503, "statement_state_unavailable", "Состояние ведомости не сопоставлено")
    raise ApiError(closed_status, "statement_closed", "Ведомость зафиксирована, подписана или закрыта")


def offering_statement_status() -> ColumnElement[str]:
    """Выбрать защитное состояние всего периода без случайного приоритета версии/GUID."""
    closed = or_(Statement.status == "closed", Statement.closed_at.is_not(None))
    signed = or_(
        Statement.status == "signed", Statement.signed_at.is_not(None), Statement.signature_stub.is_(True)
    )
    fixed = or_(Statement.status == "formed", Statement.fixed_at.is_not(None))
    status = case((closed, "closed"), (signed, "signed"), (fixed, "formed"), else_=Statement.status)
    priority = case((closed, 0), (signed, 1), (fixed, 2), (Statement.status != "draft", 3), else_=4)
    legacy = aliased(Statement)
    latest_legacy = (
        select(func.max(legacy.version))
        .where(
            legacy.offering_id == Offering.id,
            legacy.period_id == Offering.period_id,
            legacy.source_guid.is_(None),
        )
        .correlate(Offering)
        .scalar_subquery()
    )
    active = or_(
        closed,
        signed,
        Statement.status.not_in(["draft", "formed", "signed", "closed"]),
        Statement.source_guid.is_not(None),
        Statement.version == latest_legacy,
    )
    generation = (
        select(StatementPeriod.generation)
        .where(StatementPeriod.offering_id == Offering.id, StatementPeriod.period_id == Offering.period_id)
        .correlate(Offering)
        .scalar_subquery()
    )
    in_open_generation = or_(~closed, Statement.period_generation >= func.coalesce(generation, 1))
    return (
        select(status)
        .where(
            Statement.offering_id == Offering.id,
            Statement.period_id == Offering.period_id,
            active,
            in_open_generation,
        )
        .order_by(priority)
        .limit(1)
        .correlate(Offering)
        .scalar_subquery()
    )


async def read_statement_status(session: AsyncSession, offering_id: UUID) -> str | None:
    """Повторно прочитать все ведомости периода после блокировки offering."""
    return await session.scalar(
        select(offering_statement_status()).select_from(Offering).where(Offering.id == offering_id)
    )
