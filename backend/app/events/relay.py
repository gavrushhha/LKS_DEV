"""Отправка ожидающих событий с подтверждением брокера."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.outbox import OutboxEvent

EventSender = Callable[[OutboxEvent], Awaitable[None]]


def cloud_event(event: OutboxEvent) -> bytes:
    """Сериализовать неизменяемый идентификатор события в CloudEvents 1.0."""
    occurred = event.occurred_at
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=UTC)
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": str(event.id),
        "source": "/lks/education",
        "type": event.event_type,
        "time": occurred.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "subject": event.subject,
        "datacontenttype": "application/json",
        "data": event.data,
    }
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def relay_one(sessions: async_sessionmaker[AsyncSession], send: EventSender) -> bool:
    """Отправить одну заблокированную запись и отметить её после подтверждения."""
    async with sessions() as session, session.begin():
        event = await session.scalar(
            select(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
            .order_by(OutboxEvent.occurred_at, OutboxEvent.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if event is None:
            return False
        await send(event)
        event.published_at = datetime.now(UTC)
        return True
