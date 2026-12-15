"""Проверка доставки события работы через тестовые PostgreSQL и RabbitMQ."""

import json
import os
from functools import partial
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import aio_pika
import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.events.outbox import publish
from app.events.relay import relay_one
from app.events.types import THESIS_SUBMITTED
from app.models.outbox import OutboxEvent
from scripts.relay_outbox_rabbitmq import send_to_rabbit

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_submitted_through_rabbitmq_to_consumer():
    """Доставить событие реальному потребителю с подтверждением брокера."""
    dsn = os.getenv("LKS_OUTBOX_TEST_DSN", "")
    rabbit_dsn = os.getenv("LKS_T21_RABBITMQ_TEST_DSN", "")
    if not dsn or not rabbit_dsn:
        pytest.skip("Укажите отдельные тестовые LKS_OUTBOX_TEST_DSN и LKS_T21_RABBITMQ_TEST_DSN")
    database = make_url(dsn)
    broker = urlsplit(rabbit_dsn)
    vhost = unquote(broker.path.lstrip("/"))
    if database.drivername != "postgresql+asyncpg" or not (database.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL с именем *_test")
    if broker.scheme not in {"amqp", "amqps"} or not vhost.endswith("_test"):
        pytest.fail("Разрешён только выделенный RabbitMQ vhost с именем *_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    marker, version = str(uuid4()), str(uuid4())
    try:
        async with sessions() as session:
            if await session.scalar(select(OutboxEvent.id).where(OutboxEvent.published_at.is_(None))):
                pytest.skip("Для теста требуется отдельная БД без ожидающих событий")
        async with await aio_pika.connect_robust(rabbit_dsn, timeout=10) as connection:
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            exchange = await channel.declare_exchange("lks.thesis.test." + uuid4().hex, auto_delete=True)
            queue = await channel.declare_queue(exclusive=True, auto_delete=True)
            await queue.bind(exchange, routing_key=THESIS_SUBMITTED)
            async with sessions.begin() as session:
                await publish(session, THESIS_SUBMITTED, marker, {"work_id": marker, "version_id": version})
            assert await relay_one(sessions, partial(send_to_rabbit, exchange))
            message = await queue.get(timeout=10, fail=True)
            assert message is not None
            async with message.process():
                payload = json.loads(message.body)
                assert payload["type"] == THESIS_SUBMITTED
                assert payload["data"] == {"work_id": marker, "version_id": version}
                assert message.message_id == payload["id"]
            async with sessions() as session:
                event = await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker))
                assert event is not None and event.published_at is not None
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == marker))
        await engine.dispose()
