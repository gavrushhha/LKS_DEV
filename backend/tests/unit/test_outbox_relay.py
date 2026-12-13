"""Проверки формата событий и подтверждений отправки."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pamqp.commands import Basic
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from app.core.config import settings
from app.events.relay import DeliveryDeferred, cloud_event, relay_one
from app.models.outbox import OutboxEvent
from scripts.relay_outbox_kafka import (
    KafkaShutdownError,
    KafkaStatementPublisher,
    _security_options,
    send_to_kafka,
)
from scripts.relay_outbox_kafka import run as run_kafka
from scripts.relay_outbox_rabbitmq import run as run_rabbit
from scripts.relay_outbox_rabbitmq import send_to_rabbit


def sample_event() -> OutboxEvent:
    return OutboxEvent(
        id=uuid4(),
        event_type="grade.created",
        subject="grade",
        data={"value": "5"},
        occurred_at=datetime(2026, 12, 7, tzinfo=UTC),
    )


async def test_cloud_event_and_broker_confirmation() -> None:
    event = sample_event()
    envelope = json.loads(cloud_event(event))
    assert envelope == {
        "specversion": "1.0",
        "id": str(event.id),
        "source": "/lks/education",
        "type": "grade.created",
        "time": "2026-12-07T00:00:00Z",
        "subject": "grade",
        "datacontenttype": "application/json",
        "data": {"value": "5"},
    }
    exchange = MagicMock()
    exchange.publish = AsyncMock(return_value=Basic.Ack())
    await send_to_rabbit(exchange, event)
    message = exchange.publish.call_args.args[0]
    assert message.message_id == str(event.id)
    assert exchange.publish.call_args.kwargs["mandatory"] is True
    exchange.publish.return_value = Basic.Nack()
    with pytest.raises(RuntimeError):
        await send_to_rabbit(exchange, event)
    assert message.body == cloud_event(event)


async def test_relay_marks_only_after_success_and_uses_skip_locked() -> None:
    event = sample_event()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=event)
    sessions = MagicMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=session)
    sessions.return_value.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    send = AsyncMock(side_effect=RuntimeError("failure"))
    with pytest.raises(DeliveryDeferred, match="RuntimeError"):
        await relay_one(sessions, send)
    assert event.published_at is None and event.next_attempt_at is not None
    statement = session.scalar.call_args.args[0]
    assert "FOR UPDATE SKIP LOCKED" in str(statement.compile(dialect=postgresql.dialect()))
    send.side_effect = None
    assert await relay_one(sessions, send) is True
    assert event.published_at is not None and event.next_attempt_at is None
    assert send.call_args.args[0].id == event.id
    session.scalar.return_value = None
    assert await relay_one(sessions, send) is False


async def test_kafka_send_waits_for_confirmation_and_preserves_id() -> None:
    event = sample_event()
    producer = MagicMock()
    producer.send_and_wait = AsyncMock()
    await send_to_kafka(producer, "education", event)
    args = producer.send_and_wait.await_args
    assert args.args == ("education", cloud_event(event))
    assert args.kwargs["key"] == str(event.id).encode()
    assert args.kwargs["headers"] == [("content-type", b"application/cloudevents+json")]
    producer.send_and_wait.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await send_to_kafka(producer, "education", event)


@pytest.mark.parametrize("close_failed", [True, False])
async def test_kafka_restarts_only_after_successful_close(monkeypatch, close_failed) -> None:
    """Запретить повторное создание отправителя после ошибки закрытия."""
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(settings, "kafka_username", "relay")
    monkeypatch.setattr(settings, "kafka_password", SecretStr(uuid4().hex))
    first = MagicMock()
    first.start = AsyncMock(side_effect=ConnectionError("connection failed"))
    first.stop = AsyncMock(side_effect=RuntimeError("close failed") if close_failed else None)
    second = MagicMock()
    second.start = AsyncMock(side_effect=asyncio.CancelledError())
    second.stop = AsyncMock()
    factory = MagicMock(side_effect=[first, second])
    monkeypatch.setattr("scripts.relay_outbox_kafka.create_lks_engine", lambda *_: engine)
    monkeypatch.setattr("scripts.relay_outbox_kafka.async_sessionmaker", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("scripts.relay_outbox_kafka.AIOKafkaProducer", factory)
    monkeypatch.setattr("scripts.relay_outbox_kafka.asyncio.sleep", AsyncMock())
    with pytest.raises(KafkaShutdownError if close_failed else asyncio.CancelledError):
        await run_kafka("localhost:9092", "events", 0.1)
    first.stop.assert_awaited_once()
    if close_failed:
        assert factory.call_count == 1
        second.start.assert_not_awaited()
    else:
        assert factory.call_count == 2
        second.stop.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.parametrize("event_type", ["statement.formed", "statement.closed"])
async def test_kafka_statement_preserves_original_envelope_on_retry(event_type):
    """Проверить доставку исходного конверта из очереди ведомостей."""
    producer = AsyncMock()
    producer.send_and_wait.side_effect = [TimeoutError, None]
    publisher = KafkaStatementPublisher(producer, "statements")
    envelope = {
        "id": str(uuid4()),
        "specversion": "1.0",
        "type": event_type,
        "source": "/lks/statements",
        "subject": str(uuid4()),
        "data": {"offering_id": str(uuid4())},
    }
    with pytest.raises(TimeoutError):
        await publisher.publish(envelope)
    await publisher.publish(envelope)
    first, second = producer.send_and_wait.await_args_list
    assert first == second and first.args[0] == "statements"
    assert json.loads(first.args[1]) == envelope and first.kwargs["key"] == envelope["id"].encode()
    with pytest.raises(ValueError):
        await publisher.publish({**envelope, "type": "grade.created"})
    assert producer.send_and_wait.await_count == 2


@pytest.mark.parametrize("environment", ["dev", "stage", "prod"])
async def test_relays_require_service_credentials_before_connecting(monkeypatch, environment):
    """Исключить попытки подключения без служебной пары, включая guest в AMQP."""
    monkeypatch.setattr(settings, "app_env", environment)
    producer = MagicMock(side_effect=AssertionError)
    connection = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr("scripts.relay_outbox_kafka.AIOKafkaProducer", producer)
    monkeypatch.setattr("scripts.relay_outbox_rabbitmq.aio_pika.connect_robust", connection)
    for login, password in [("", ""), ("relay", ""), ("", uuid4().hex), ("relay", " ")]:
        monkeypatch.setattr(settings, "kafka_username", login)
        monkeypatch.setattr(settings, "kafka_password", SecretStr(password))
        with pytest.raises(ValueError, match="KAFKA_USERNAME"):
            await run_kafka("unused", "test", 1)
    for auth in ("", "relay@", ":test@", "guest:test@", "%67uest:test@", "relay:%20@"):
        monkeypatch.setattr(settings, "rabbitmq_dsn", SecretStr(f"amqp://{auth}unused/"))
        with pytest.raises(ValueError, match="RABBITMQ_DSN"):
            await run_rabbit("test", 1)
    producer.assert_not_called()
    connection.assert_not_awaited()


@pytest.mark.parametrize("environment", ["dev", "stage", "prod"])
async def test_relays_use_configured_service_credentials(monkeypatch, environment):
    """Проверить защищённый Kafka и передачу выделенной учётной записи AMQP."""
    monkeypatch.setattr(settings, "app_env", environment)
    monkeypatch.setattr(settings, "kafka_username", "relay")
    monkeypatch.setattr(settings, "kafka_password", SecretStr(uuid4().hex))
    options = _security_options()
    assert options["security_protocol"] == "SASL_SSL"
    assert options["sasl_plain_username"] == "relay"
    assert options["sasl_plain_password"] == settings.kafka_password.get_secret_value()
    assert options["ssl_context"].check_hostname
    dsn = f"amqp://relay:{uuid4().hex}@unused/"
    monkeypatch.setattr(settings, "rabbitmq_dsn", SecretStr(dsn))
    connection = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr("scripts.relay_outbox_rabbitmq.aio_pika.connect_robust", connection)
    with pytest.raises(asyncio.CancelledError):
        await run_rabbit("test", 1)
    connection.assert_awaited_once_with(dsn, timeout=10)
