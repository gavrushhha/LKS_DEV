"""Проверка доставки outbox через отдельные PostgreSQL и RabbitMQ."""

import asyncio
import json
import os
from functools import partial
from uuid import uuid4

import aio_pika
import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.events.outbox import publish
from app.events.relay import DeliveryDeferred, relay_one
from app.events.types import GRADE_CREATED, SCHEDULE_SYNC_COMPLETED
from app.models.outbox import OutboxEvent
from scripts.relay_outbox_rabbitmq import send_to_rabbit

pytestmark = pytest.mark.integration


async def test_rabbit_outbox_retry_after_confirmation() -> None:
    """Проверить маршрутизацию и повтор после сбоя с прежним ID."""
    dsn = os.environ.get("LKS_OUTBOX_TEST_DSN", "")
    amqp = os.environ.get("LKS_OUTBOX_TEST_RABBITMQ", "")
    if not dsn or not amqp:
        pytest.skip("Нужны отдельные тестовые PostgreSQL и RabbitMQ")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    marker = str(uuid4())
    sync_marker = str(uuid4())
    try:
        async with sessions() as session:
            pending = select(OutboxEvent.id).where(OutboxEvent.published_at.is_(None)).limit(1)
            if await session.scalar(pending):
                pytest.skip("Тест требует отдельную БД без ожидающих событий")
        async with sessions.begin() as session:
            await publish(session, GRADE_CREATED, marker, {"grade_id": marker, "value": "5"})
        async with sessions.begin() as session:
            await publish(session, SCHEDULE_SYNC_COMPLETED, sync_marker, {"rows": 1})
        async with await aio_pika.connect_robust(amqp) as connection:
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            exchange = await channel.declare_exchange(
                "lks-test-" + uuid4().hex, aio_pika.ExchangeType.TOPIC, auto_delete=True
            )
            queue = await channel.declare_queue("", exclusive=True, auto_delete=True)
            await queue.bind(exchange, routing_key=SCHEDULE_SYNC_COMPLETED)
            send = partial(send_to_rabbit, exchange)
            with pytest.raises(DeliveryDeferred, match="DeliveryError|PublishError"):
                await relay_one(sessions, send, retry_seconds=0.1)
            assert await relay_one(sessions, send)
            ready = await queue.get(timeout=5)
            assert json.loads(ready.body)["subject"] == sync_marker
            await ready.ack()
            await asyncio.sleep(0.12)
            async with sessions() as session:
                event = await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker))
                assert event is not None and event.published_at is None
                event_id = str(event.id)
            await queue.bind(exchange, routing_key=GRADE_CREATED)
            consumed = {}

            async def fail_after_confirmation(event: OutboxEvent) -> None:
                await send(event)
                raise RuntimeError("simulated failure")

            with pytest.raises(DeliveryDeferred, match="RuntimeError"):
                await relay_one(sessions, fail_after_confirmation, retry_seconds=0.1)
            await asyncio.sleep(0.12)
            assert await relay_one(sessions, send)
            for _ in range(2):
                message = await queue.get(timeout=5)
                body = json.loads(message.body)
                assert message.message_id == body["id"] == event_id
                assert body["type"] == GRADE_CREATED and body["subject"] == marker
                assert body["specversion"] == "1.0"
                assert body["data"] == {"grade_id": marker, "value": "5"}
                assert consumed.setdefault(body["id"], body) == body
                await message.ack()
            assert list(consumed) == [event_id]
            async with sessions() as session:
                event = await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker))
                assert event is not None and event.published_at is not None
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject.in_([marker, sync_marker])))
        await engine.dispose()
