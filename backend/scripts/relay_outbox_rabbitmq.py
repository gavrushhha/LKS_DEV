"""Отправка outbox в заранее настроенный exchange RabbitMQ."""

import argparse
import asyncio
from contextlib import suppress
from functools import partial
from urllib.parse import unquote, urlsplit

import aio_pika
from pamqp.commands import Basic
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging, get_logger
from app.events.relay import DeliveryDeferred, cloud_event, relay_one
from app.models.outbox import OutboxEvent
from scripts._common import validate_lks_write_dsn

logger = get_logger(__name__)


async def send_to_rabbit(exchange: aio_pika.abc.AbstractExchange, event: OutboxEvent) -> None:
    """Дождаться подтверждения маршрутизированного постоянного сообщения."""
    message = aio_pika.Message(
        cloud_event(event),
        content_type="application/cloudevents+json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        message_id=str(event.id),
    )
    result = await exchange.publish(message, routing_key=event.event_type, mandatory=True, timeout=10)
    if not isinstance(result, Basic.Ack):
        raise RuntimeError("RabbitMQ did not confirm event")


async def run(exchange_name: str, interval: float) -> None:
    """Повторять отправку неподтверждённых записей до остановки процесса."""
    dsn = settings.rabbitmq_dsn.get_secret_value()
    url = urlsplit(dsn)
    username = unquote(url.username or "").strip()
    if not username or username.casefold() == "guest" or not unquote(url.password or "").strip():
        raise ValueError("Для RabbitMQ необходим служебный RABBITMQ_DSN")
    logger.info("outbox_rabbit_relay_started")
    engine = create_lks_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        while True:
            try:
                async with await aio_pika.connect_robust(dsn, timeout=10) as connection:
                    channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
                    exchange = await channel.get_exchange(exchange_name, ensure=True)

                    send = partial(send_to_rabbit, exchange)

                    while True:
                        if not await relay_one(sessions, send, retry_seconds=interval):
                            await asyncio.sleep(interval)
            except DeliveryDeferred as exc:
                logger.warning("outbox_delivery_deferred", error_type=exc.error_type, retry_seconds=interval)
            except Exception as exc:
                logger.warning("outbox_relay_failed", error_type=type(exc).__name__)
                await asyncio.sleep(interval)
    finally:
        await engine.dispose()
        logger.info("outbox_rabbit_relay_stopped")


def main() -> None:
    """Принять имя существующего exchange и запустить отправщик."""
    parser = argparse.ArgumentParser(description="Публикация outbox в RabbitMQ")
    parser.add_argument("--exchange", required=True, help="существующий exchange")
    parser.add_argument("--interval", type=float, default=5.0, help="пауза между проверками, секунды")
    args = parser.parse_args()
    if not args.exchange.strip() or args.interval <= 0:
        parser.error("Укажите имя exchange и положительный интервал")
    configure_logging(settings.log_level)
    with suppress(KeyboardInterrupt):
        asyncio.run(run(args.exchange, args.interval))


if __name__ == "__main__":
    main()
