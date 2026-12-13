"""Доставка очереди ЛКС в Тандем и проверка связи с REST-адаптером."""

import argparse
import asyncio
import logging
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging
from app.integrations.tandem.client import BusError, TandemBusClient
from app.integrations.tandem.worker import deliver_one
from app.models.tandem_outbox import TandemOutbox
from scripts._common import validate_lks_write_dsn

logger = structlog.get_logger(__name__)


async def _log_queue_metrics(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session:
        count, oldest = (
            await session.execute(
                select(func.count(), func.min(TandemOutbox.created_at)).where(
                    TandemOutbox.delivered_at.is_(None)
                )
            )
        ).one()
    if oldest is not None and oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)
    lag = max(0.0, (datetime.now(UTC) - oldest).total_seconds()) if oldest is not None else 0.0
    logger.info("tandem_outbox_metrics", pending_count=count, oldest_pending_seconds=lag)


async def _status(dsn: str) -> int:
    engine = create_lks_engine(dsn)
    row = TandemOutbox
    try:
        async with async_sessionmaker(engine)() as session:
            totals = await session.execute(
                select(
                    row.source_table,
                    func.count().filter(row.delivered_at.is_not(None)).label("delivered"),
                    func.count().filter(row.delivered_at.is_(None)).label("pending"),
                    func.count()
                    .filter(row.delivered_at.is_(None), row.last_error.is_not(None))
                    .label("retry"),
                )
                .group_by(row.source_table)
                .order_by(row.source_table)
            )
            for summary in totals.mappings():
                logger.info("tandem_outbox_table", **summary)
            errors = await session.execute(
                select(
                    row.message_id,
                    row.source_table,
                    row.record_id,
                    row.attempts,
                    row.next_attempt_at,
                    row.last_error,
                )
                .where(row.delivered_at.is_(None), row.last_error.is_not(None))
                .order_by(row.id)
                .limit(20)
            )
            for detail in errors.mappings():
                logger.warning("tandem_delivery_deferred", **detail)
    finally:
        await engine.dispose()
    return 0


async def run(once: bool, probe: list[str] | None) -> int:
    """Запустить доставку или проверить доступ к конкретному объекту."""
    settings = get_settings()
    async with httpx.AsyncClient(timeout=settings.tandem_bus_timeout_seconds) as http:
        client = TandemBusClient(
            http,
            base_url=settings.tandem_bus_url,
            username=settings.tandem_bus_username,
            password=settings.tandem_bus_password.get_secret_value(),
            source=settings.tandem_bus_source,
            destination=settings.tandem_bus_destination,
            timeout_seconds=settings.tandem_bus_timeout_seconds,
        )
        if probe is not None:
            record = await client.retrieve(probe[0], UUID(probe[1]))
            if record is None:
                logger.error("tandem_probe_record_absent")
                return 1
            logger.info("tandem_probe_record_found")
            return 0
        dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
        engine = create_lks_engine(dsn)
        sessions = async_sessionmaker(engine)
        next_metrics = 0.0
        try:
            while True:
                try:
                    if monotonic() >= next_metrics:
                        try:
                            await _log_queue_metrics(sessions)
                        except (ConnectionError, TimeoutError, SQLAlchemyError) as exc:
                            logger.warning("tandem_outbox_metrics_failed", error_type=type(exc).__name__)
                        next_metrics = monotonic() + 30.0
                    result = await deliver_one(sessions, client)
                except (ConnectionError, TimeoutError, SQLAlchemyError) as exc:
                    logger.error("tandem_outbox_database_error", error_type=type(exc).__name__)
                    if once:
                        return 1
                    await asyncio.sleep(5)
                    continue
                if result == "retry":
                    logger.warning("tandem_outbox_retry")
                if once:
                    logger.info("tandem_outbox_once", result=result)
                    return int(result == "retry")
                if result == "idle":
                    await asyncio.sleep(1)
        finally:
            await engine.dispose()


def main() -> int:
    """Прочитать параметры и вернуть код завершения для автоматизации."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="обработать одно доступное событие")
    mode.add_argument("--probe", nargs=2, metavar=("ENTITY", "GUID"), help="проверить доступ к записи")
    mode.add_argument("--status", action="store_true", help="показать состояние очереди и причины повторов")
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        if args.status:
            return asyncio.run(_status(validate_lks_write_dsn(get_settings().lks_db_dsn.get_secret_value())))
        return asyncio.run(run(args.once, args.probe))
    except (BusError, ValueError) as exc:
        logger.error("tandem_worker_error", reason=str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
