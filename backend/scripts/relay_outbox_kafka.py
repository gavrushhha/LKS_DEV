"""Отправка outbox в заданный topic Kafka."""

import argparse
import asyncio
import json
import ssl
from contextlib import suppress
from functools import partial
from typing import Any
from uuid import UUID

from aiokafka import AIOKafkaProducer  # type: ignore[import-untyped]
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging, get_logger
from app.events.relay import DeliveryDeferred, cloud_event, relay_one
from app.events.statement_delivery import deliver_statement_event
from app.events.types import STATEMENT_CLOSED, STATEMENT_FORMED
from app.models.outbox import OutboxEvent
from scripts._common import validate_lks_write_dsn

logger = get_logger(__name__)
_KAFKA_TIMEOUT_SECONDS = 10.0


class KafkaShutdownError(Exception):
    """Невозможность подтвердить завершение отправителя перед переподключением."""


async def send_to_kafka(producer: AIOKafkaProducer, topic: str, event: OutboxEvent) -> None:
    """Дождаться подтверждения записи CloudEvent в Kafka."""
    await _send(producer, topic, cloud_event(event), event.id)


class KafkaStatementPublisher:
    """Адаптер уже сформированного конверта ведомости без второго outbox."""

    def __init__(self, producer: AIOKafkaProducer, topic: str) -> None:
        self._producer = producer
        self._topic = topic

    async def publish(self, envelope: dict[str, object]) -> None:
        """Отправить сохранённый CloudEvent ведомости без смены идентификатора."""
        if (
            envelope.get("type") not in {STATEMENT_FORMED, STATEMENT_CLOSED}
            or envelope.get("specversion") != "1.0"
        ):
            raise ValueError("Некорректный конверт ведомости")
        event_id = UUID(str(envelope["id"]))
        body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        await _send(self._producer, self._topic, body, event_id)


async def _send(producer: AIOKafkaProducer, topic: str, body: bytes, event_id: UUID) -> None:
    async with asyncio.timeout(_KAFKA_TIMEOUT_SECONDS):
        await producer.send_and_wait(
            topic,
            body,
            key=str(event_id).encode("utf-8"),
            headers=[("content-type", b"application/cloudevents+json")],
        )


def _security_options() -> dict[str, Any]:
    username = settings.kafka_username.strip()
    password = settings.kafka_password.get_secret_value()
    if not username or not password.strip():
        raise ValueError("Для Kafka необходимы служебные KAFKA_USERNAME и KAFKA_PASSWORD")
    return {
        "security_protocol": "SASL_SSL",
        "ssl_context": ssl.create_default_context(),
        "sasl_mechanism": "PLAIN",
        "sasl_plain_username": username,
        "sasl_plain_password": password,
    }


async def run(bootstrap: str, topic: str, interval: float, *, statements: bool = False) -> None:
    """Повторять отправку неподтверждённых записей до остановки процесса."""
    security = _security_options()
    logger.info("outbox_kafka_relay_started")
    engine = create_lks_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        while True:
            producer = AIOKafkaProducer(
                bootstrap_servers=bootstrap, enable_idempotence=True, acks="all", **security
            )
            pause = False
            try:
                await producer.start()
                send = partial(send_to_kafka, producer, topic)
                publisher = KafkaStatementPublisher(producer, topic)
                while True:
                    if statements:
                        idle = await deliver_statement_event(sessions, publisher) == "idle"
                    else:
                        idle = not await relay_one(sessions, send, retry_seconds=interval)
                    if idle:
                        await asyncio.sleep(interval)
            except DeliveryDeferred as exc:
                logger.warning("outbox_delivery_deferred", error_type=exc.error_type, retry_seconds=interval)
            except Exception as exc:
                logger.warning("outbox_kafka_relay_failed", error_type=type(exc).__name__)
                pause = True
            finally:
                try:
                    async with asyncio.timeout(_KAFKA_TIMEOUT_SECONDS):
                        await producer.stop()
                except Exception as exc:
                    # После прерванного stop() фоновые повторы могут продолжаться.
                    # Новый отправитель допустим только в новом процессе после выхода этого.
                    logger.error("outbox_kafka_close_failed", error_type=type(exc).__name__)
                    raise KafkaShutdownError from None
            if pause:
                await asyncio.sleep(interval)
    finally:
        await engine.dispose()
        logger.info("outbox_kafka_relay_stopped")


def main() -> int:
    """Принять адрес Kafka и существующий topic."""
    parser = argparse.ArgumentParser(description="Публикация outbox в Kafka")
    parser.add_argument("--bootstrap", required=True, help="адреса брокеров Kafka")
    parser.add_argument("--statements", action="store_true", help="обрабатывать только очередь ведомостей")
    parser.add_argument("--topic", required=True, help="существующий topic")
    parser.add_argument("--interval", type=float, default=5.0, help="пауза между проверками, секунды")
    args = parser.parse_args()
    if not args.bootstrap.strip() or not args.topic.strip() or args.interval <= 0:
        parser.error("Укажите брокер, topic и положительный интервал")
    configure_logging(settings.log_level)
    try:
        with suppress(KeyboardInterrupt):
            asyncio.run(run(args.bootstrap, args.topic, args.interval, statements=args.statements))
    except KafkaShutdownError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
