"""Доставка предметного outbox с подтверждением и устойчивым идентификатором."""

from datetime import UTC, datetime
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.statement_support import StatementEvent


class StatementEventPublisher(Protocol):
    """Подтверждаемая публикация CloudEvents в брокер."""

    async def publish(self, envelope: dict[str, object]) -> None:
        """Дождаться подтверждения брокера или сообщить об ошибке."""
        ...


async def deliver_statement_event(
    sessions: async_sessionmaker[AsyncSession], publisher: StatementEventPublisher
) -> Literal["idle", "delivered"]:
    """Отправить событие; при сбое или потере подтверждения оставить его для повтора."""
    async with sessions.begin() as session:
        event = await session.scalar(
            select(StatementEvent)
            .where(StatementEvent.delivered_at.is_(None))
            .order_by(StatementEvent.created_at, StatementEvent.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if event is None:
            return "idle"
        event.attempts += 1
        await publisher.publish(event.envelope)
        event.delivered_at = datetime.now(UTC)
        return "delivered"
