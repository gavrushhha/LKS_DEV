"""Загрузка нагрузки преподавателя за полный учебный период."""

import argparse
import asyncio
from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging
from app.services.workload_sync import sync_workload
from app.source.tandem.client import TandemClient
from scripts._common import validate_lks_write_dsn


async def sync(teacher_id: UUID, period_id: UUID, date_from: date, date_to: date) -> None:
    """Запустить синхронизацию с раздельными подключениями к источнику и ЛКС."""
    engine = create_lks_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    source = TandemClient()
    try:
        async with async_sessionmaker(engine)() as session:
            await sync_workload(session, source, teacher_id, period_id, date_from, date_to)
    finally:
        try:
            await source.close()
        finally:
            await engine.dispose()


def main() -> None:
    """Принять границы учебного периода и запустить импорт."""
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--teacher-id", type=UUID, required=True)
    parser.add_argument("--period-id", type=UUID, required=True)
    parser.add_argument("--date-from", type=date.fromisoformat, required=True)
    parser.add_argument("--date-to", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    if args.date_from > args.date_to:
        parser.error("Начало периода позже окончания")
    try:
        asyncio.run(sync(args.teacher_id, args.period_id, args.date_from, args.date_to))
    except ApiError as exc:
        parser.exit(1, f"{exc.code}: {exc.title}\n")
    except Exception as exc:
        parser.exit(1, f"Не удалось загрузить учебную нагрузку ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
