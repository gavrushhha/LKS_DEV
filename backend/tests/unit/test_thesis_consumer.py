"""Проверка доставки события отправки работы из outbox потребителю."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.events.outbox import publish
from app.events.relay import DeliveryDeferred, cloud_event, relay_one
from app.events.types import THESIS_SUBMITTED
from app.models.outbox import OutboxEvent


class RelaySession:
    """Адаптер SQLite-сессии для проверки обработчика очереди."""

    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.session.commit()
        else:
            self.session.rollback()

    def begin(self):
        return self

    async def scalar(self, query):
        return self.session.scalar(query)


@pytest.mark.asyncio
async def test_submitted_event_reaches_consumer_after_retry():
    """Повторно доставить событие с прежним ID после временного отказа."""
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"education": None}})
    OutboxEvent.__table__.create(engine)
    work_id, version_id = uuid4(), uuid4()
    with Session(engine, expire_on_commit=False) as session:
        await publish(
            session, THESIS_SUBMITTED, str(work_id), {"work_id": str(work_id), "version_id": str(version_id)}
        )
        session.commit()
        event = session.scalars(select(OutboxEvent)).one()
        event_id = str(event.id)
        deliveries = []

        async def send_to_consumer(record):
            message = json.loads(cloud_event(record))
            if not deliveries:
                deliveries.append(message)
                raise ConnectionError("broker unavailable")
            deliveries.append(message)

        with pytest.raises(DeliveryDeferred):
            await relay_one(lambda: RelaySession(session), send_to_consumer, retry_seconds=0)
        assert event.published_at is None and event.next_attempt_at is not None
        assert await relay_one(lambda: RelaySession(session), send_to_consumer)
        assert event.published_at is not None
        assert [item["id"] for item in deliveries] == [event_id, event_id]
        assert deliveries[-1]["type"] == THESIS_SUBMITTED
        assert deliveries[-1]["data"] == {"work_id": str(work_id), "version_id": str(version_id)}
    engine.dispose()
