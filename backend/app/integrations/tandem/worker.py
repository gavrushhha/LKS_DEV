"""Доставка изменений из локальной очереди в порядке записи."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.integrations.tandem.client import BusError, TandemBusClient
from app.integrations.tandem.mapping import resolve
from app.models.tandem_outbox import TandemOutbox

type Delivery = Literal["idle", "delivered", "retry"]


async def deliver_one(sessions: async_sessionmaker[AsyncSession], client: TandemBusClient) -> Delivery:
    """Обработать доступное событие и сохранить подтверждение или срок следующей попытки."""
    row = TandemOutbox
    earlier = aliased(TandemOutbox)
    # Порядок нужен внутри одной части результата. Общая запись блокируется при разрешении привязки.
    same_result_aspect = and_(
        row.payload["lesson_id"].as_string() == earlier.payload["lesson_id"].as_string(),
        row.payload["student_id"].as_string() == earlier.payload["student_id"].as_string(),
        or_(
            row.source_table == "attendance",
            and_(
                row.source_table == "grade",
                row.payload["grade_type"].as_string() == earlier.payload["grade_type"].as_string(),
            ),
        ),
    )
    predecessor = select(earlier.id).where(
        earlier.id < row.id,
        earlier.delivered_at.is_(None),
        earlier.source_table == row.source_table,
        or_(earlier.record_id == row.record_id, same_result_aspect),
    )
    query = (
        select(row)
        .where(row.delivered_at.is_(None), row.next_attempt_at <= func.now(), ~predecessor.exists())
        .order_by(row.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    async with sessions.begin() as session:
        event = await session.scalar(query)
        if event is None:
            return "idle"
        try:
            mutation = await resolve(session, event, client)
            if mutation is not None:
                await client.send(
                    event.message_id, mutation.operation, mutation.entity, mutation.record_id, mutation.fields
                )
        except BusError as exc:
            event.attempts += 1
            delay = min(3600, 2 ** min(event.attempts, 12))
            event.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay)
            event.last_error = str(exc)
            return "retry"
        event.attempts += 1
        event.delivered_at = datetime.now(UTC)
        event.last_error = None
        event.payload = {}
        return "delivered"
