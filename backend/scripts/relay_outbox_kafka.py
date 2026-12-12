"""Отправка outbox в заданный topic Kafka."""

import argparse
import asyncio
from contextlib import suppress
from functools import partial

from aiokafka import AIOKafkaProducer  # type: ignore[import-untyped]
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging, get_logger
from app.events.relay import cloud_event, relay_one
from app.models.outbox import OutboxEvent

logger = get_logger(__name__)


async def send_to_kafka(producer: AIOKafkaProducer, topic: str, event: OutboxEvent) -> None:
    """Дождаться подтверждения записи CloudEvent в Kafka."""
    async with asyncio.timeout(10):
        await producer.send_and_wait(
            topic, cloud_event(event), key=str(event.id).encode("utf-8"),
            headers=[("content-type", b"application/cloudevents+json")],
        )


async def run(bootstrap: str, topic: str, interval: float) -> None:
    """Повторять отправку неподтверждённых записей до остановки процесса."""
    engine = create_lks_engine(settings.lks_db_dsn.get_secret_value())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        while True:
            producer = AIOKafkaProducer(bootstrap_servers=bootstrap, enable_idempotence=True, acks="all")
            try:
                await producer.start()
                send = partial(send_to_kafka, producer, topic)
                while True:
                    if not await relay_one(sessions, send):
                        await asyncio.sleep(interval)
            except Exception as exc:
                logger.warning("outbox_kafka_relay_failed", error_type=type(exc).__name__)
                await asyncio.sleep(interval)
            finally:
                try:
                    await producer.stop()
                except Exception as exc:
                    logger.warning("outbox_kafka_close_failed", error_type=type(exc).__name__)
    finally:
        await engine.dispose()


def main() -> None:
    """Принять адрес Kafka и существующий topic."""
    parser = argparse.ArgumentParser(description="Публикация outbox в Kafka")
    parser.add_argument("--bootstrap", required=True, help="адреса брокеров Kafka")
    parser.add_argument("--topic", required=True, help="существующий topic")
    parser.add_argument("--interval", type=float, default=5.0, help="пауза между проверками, секунды")
    args = parser.parse_args()
    if not args.bootstrap.strip() or not args.topic.strip() or args.interval <= 0:
        parser.error("Укажите брокер, topic и положительный интервал")
    configure_logging(settings.log_level)
    with suppress(KeyboardInterrupt):
        asyncio.run(run(args.bootstrap, args.topic, args.interval))


if __name__ == "__main__":
    main()
