"""Служебная подготовка уведомлений о справках в transactional outbox."""

import argparse
import asyncio
from contextlib import suppress

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging
from app.integrations.sick_leave_recipients import ConfiguredSickLeaveRecipients
from app.services.sick_leave_notifications import prepare_one, run_notifications
from scripts._common import validate_lks_write_dsn


async def run(once: bool, interval: float) -> None:
    """Открыть общий пул процесса и обработать очередь с серверными назначениями."""
    recipients = ConfiguredSickLeaveRecipients.from_file(settings.sick_leave_recipient_bindings_file)
    engine = create_lks_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if once:
            await prepare_one(sessions, recipients)
        else:
            await run_notifications(sessions, recipients, interval)
    finally:
        await engine.dispose()


def main() -> None:
    """Запустить служебный worker или одну обработку без внешней рассылки."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="обработать одно готовое задание")
    parser.add_argument("--interval", type=float, default=5.0, help="пауза при пустой очереди, секунды")
    args = parser.parse_args()
    if not 0 < args.interval <= 60:
        parser.error("Интервал должен быть больше нуля и не больше 60 секунд")
    configure_logging(settings.log_level)
    try:
        with suppress(KeyboardInterrupt):
            asyncio.run(run(args.once, args.interval))
    except ApiError as exc:
        parser.exit(1, f"{exc.title}\n")


if __name__ == "__main__":
    main()
