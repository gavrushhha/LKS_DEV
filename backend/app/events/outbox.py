"""Транзакционная запись событий CloudEvents в БД ЛКС."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.events.types import ALL_EVENTS
from app.models.outbox import OutboxEvent


async def publish(session: AsyncSession, event_type: str, subject: str, data: dict[str, Any]) -> None:
    """Добавить событие в текущую транзакцию без самостоятельного commit."""
    if event_type not in ALL_EVENTS:
        raise ValueError("Unknown event type")
    session.add_all([OutboxEvent(id=uuid4(), event_type=event_type, subject=subject,
                                data=data, occurred_at=datetime.now(UTC))])
