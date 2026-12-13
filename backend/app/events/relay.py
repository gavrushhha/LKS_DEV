"""Отправка ожидающих событий с подтверждением брокера."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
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


class DeliveryDeferred(Exception):
    """Сохранённая отсрочка повторной отправки одной записи."""

    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type


async def relay_one(
    sessions: async_sessionmaker[AsyncSession], send: EventSender, *, retry_seconds: float = 5.0
) -> bool:
    """Отправить готовую запись или сохранить срок повтора при отказе брокера."""
    failure = None
    async with sessions() as session, session.begin():
        event = await session.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.published_at.is_(None),
                or_(OutboxEvent.next_attempt_at.is_(None), OutboxEvent.next_attempt_at <= datetime.now(UTC)),
            )
            # Если переподключение заняло дольше паузы, старый отказ всё равно уступит уже готовым строкам.
            .order_by(func.coalesce(OutboxEvent.next_attempt_at, OutboxEvent.occurred_at), OutboxEvent.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if event is None:
            return False
        try:
            await send(event)
        except Exception as exc:
            event.next_attempt_at = datetime.now(UTC) + timedelta(seconds=retry_seconds)
            failure = DeliveryDeferred(type(exc).__name__)
        else:
            event.next_attempt_at = None
            event.published_at = datetime.now(UTC)
    # Передать безопасную ошибку только после фиксации отсрочки, сохранив исходный ID.
    if failure is not None:
        raise failure
    return True
