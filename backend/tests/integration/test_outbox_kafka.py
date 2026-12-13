"""Проверка доставки outbox через отдельные PostgreSQL и Kafka."""

import asyncio
import json
import os
from functools import partial
from uuid import uuid4

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.events.outbox import publish
from app.events.relay import DeliveryDeferred, relay_one
from app.events.types import GRADE_CREATED
from app.models.outbox import OutboxEvent
from scripts.relay_outbox_kafka import _security_options, send_to_kafka

pytestmark = pytest.mark.integration


async def test_kafka_outbox_retry_after_confirmation(monkeypatch) -> None:
    """Проверить публикацию и повтор после сбоя с прежним ID."""
    dsn = os.environ.get("LKS_OUTBOX_TEST_DSN", "")
    bootstrap = os.environ.get("LKS_OUTBOX_TEST_KAFKA", "")
    if not dsn or not bootstrap:
        pytest.skip("Нужны отдельные тестовые PostgreSQL и Kafka")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL БД с именем *_test")
    # Учётные данные приложения никогда не передаются на адрес тестового брокера.
    monkeypatch.setattr(settings, "kafka_username", os.environ.get("LKS_OUTBOX_TEST_KAFKA_USERNAME", ""))
    monkeypatch.setattr(
        settings, "kafka_password", SecretStr(os.environ.get("LKS_OUTBOX_TEST_KAFKA_PASSWORD", ""))
    )
    security = _security_options()
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    marker = str(uuid4())
    topic = "lks-test-" + uuid4().hex
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, **security)
    producer = AIOKafkaProducer(bootstrap_servers=bootstrap, enable_idempotence=True, acks="all", **security)
    consumer = AIOKafkaConsumer(
        topic, bootstrap_servers=bootstrap, auto_offset_reset="earliest", enable_auto_commit=False, **security
    )
    topic_created = False
    try:
        async with sessions() as session:
            pending = select(OutboxEvent.id).where(OutboxEvent.published_at.is_(None)).limit(1)
            if await session.scalar(pending):
                pytest.skip("Тест требует отдельную БД без ожидающих событий")
        await admin.start()
        await admin.create_topics([NewTopic(name=topic, num_partitions=1, replication_factor=1)])
        topic_created = True
        consumed = {}
        await producer.start()
        await consumer.start()
        async with sessions.begin() as session:
            await publish(session, GRADE_CREATED, marker, {"grade_id": marker, "value": "5"})
        async with sessions() as session:
            event = await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker))
            assert event is not None
            event_id = str(event.id)
        send = partial(send_to_kafka, producer, topic)

        async def fail_after_confirmation(event: OutboxEvent) -> None:
            await send(event)
            raise RuntimeError("simulated failure")

        with pytest.raises(DeliveryDeferred, match="RuntimeError"):
            await relay_one(sessions, fail_after_confirmation, retry_seconds=0.1)
        async with sessions() as session:
            event = await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker))
            assert event is not None and event.published_at is None
        await asyncio.sleep(0.12)
        assert await relay_one(sessions, send)
        async with asyncio.timeout(30):
            for _ in range(2):
                message = await consumer.getone()
                body = json.loads(message.value)
                assert message.key.decode() == body["id"] == event_id
                assert body["type"] == GRADE_CREATED and body["subject"] == marker
                assert body["specversion"] == "1.0"
                assert body["data"] == {"grade_id": marker, "value": "5"}
                assert consumed.setdefault(body["id"], body) == body
        assert list(consumed) == [event_id]
        async with sessions() as session:
            event = await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker))
            assert event is not None and event.published_at is not None
    finally:
        await consumer.stop()
        await producer.stop()
        if topic_created:
            await admin.delete_topics([topic])
        await admin.close()
        async with sessions.begin() as session:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == marker))
        await engine.dispose()
