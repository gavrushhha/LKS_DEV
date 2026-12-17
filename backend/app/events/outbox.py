"""Транзакционная запись событий CloudEvents в БД ЛКС."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.events.types import ALL_EVENTS, SCHEDULE_SYNC_COMPLETED
from app.models.outbox import OutboxEvent


async def publish(
    session: AsyncSession,
    event_type: str,
    subject: str,
    data: dict[str, Any],
    *,
    event_id: UUID | None = None,
) -> None:
    """Добавить событие в текущую транзакцию без самостоятельного commit."""
    if event_type not in ALL_EVENTS:
        raise ValueError("Unknown event type")
    values = {
        "id": event_id if event_id is not None else uuid4(),
        "event_type": event_type,
        "subject": subject,
        "data": data,
        "occurred_at": datetime.now(UTC),
    }
    # В старых установках только снимки лежат в public. Очередь всегда читает education.
    if (
        event_type == SCHEDULE_SYNC_COMPLETED
        and session.get_bind().get_execution_options().get("schema_translate_map", {}).get("education")
        == "public"
    ):
        await session.execute(
            insert(OutboxEvent).values(**values),
            execution_options={"schema_translate_map": {"education": "education"}},
        )
    else:
        session.add_all([OutboxEvent(**values)])
