"""Операционный запуск подтверждаемой доставки предметного outbox ведомостей."""

import argparse
import asyncio

import aio_pika
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import get_settings
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging, get_logger
from app.events.statement_delivery import deliver_statement_event
from app.integrations.statement_publisher import AmqpStatementPublisher
from app.models.statement_support import StatementEvent
from scripts._common import validate_lks_write_dsn

logger = get_logger(__name__)


async def run(*, once: bool, status: bool) -> int:
    """Показать счётчик либо доставить через явно настроенный exchange."""
    settings = get_settings()
    if not status and not settings.statement_events_exchange:
        raise ValueError("Для доставки необходимо настроить STATEMENT_EVENTS_EXCHANGE")
    engine = create_lks_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    sessions = async_sessionmaker(engine)
    try:
        if status:
            async with sessions() as session:
                pending = await session.scalar(
                    select(func.count())
                    .select_from(StatementEvent)
                    .where(StatementEvent.delivered_at.is_(None))
                )
            logger.info("statement_outbox_status", pending=pending)
            return 0
        # Пассивная проверка не создаёт топологию и подписчиков.
        connection = await aio_pika.connect_robust(settings.rabbitmq_dsn.get_secret_value(), timeout=5)
        async with connection:
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            exchange = await channel.get_exchange(settings.statement_events_exchange, ensure=True)
            publisher = AmqpStatementPublisher(exchange)
            while True:
                try:
                    result = await deliver_statement_event(sessions, publisher)
                except Exception as exc:
                    logger.warning("statement_delivery_failed", error_type=type(exc).__name__)
                    if once:
                        return 1
                    await asyncio.sleep(5)
                else:
                    if once:
                        logger.info("statement_delivery_once", result=result)
                        return 0
                    if result == "idle":
                        await asyncio.sleep(1)
    finally:
        await engine.dispose()


def main() -> int:
    """Запустить отдельный служебный процесс без HTTP публикации."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="обработать одно событие")
    mode.add_argument("--status", action="store_true", help="показать счётчик без подключения к брокеру")
    args = parser.parse_args()
    configure_logging()
    try:
        return asyncio.run(run(once=args.once, status=args.status))
    except Exception as exc:
        logger.error("statement_worker_failed", error_type=type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
