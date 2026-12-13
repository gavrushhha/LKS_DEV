"""Ручная загрузка расписания Тандема в локальную БД ЛКС."""

import argparse
import asyncio
from datetime import date
from typing import cast

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging
from app.core.schedule_cache import ScheduleCache, create_schedule_cache_redis
from app.services.schedule_source_monitor import ScheduleSourceMonitor
from app.services.snapshot_sync import sync_schedule_snapshot
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import FilterKind, TandemScheduleReader
from scripts._common import validate_lks_write_dsn


def main() -> None:
    """Разобрать параметры и запустить одну загрузку расписания."""
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(description="Загрузить область расписания в БД ЛКС")
    parser.add_argument("kind", choices=("group", "teacher", "room", "student"))
    parser.add_argument("source_id", type=int)
    parser.add_argument("date_from", type=date.fromisoformat)
    parser.add_argument("date_to", type=date.fromisoformat)
    args = parser.parse_args()
    asyncio.run(_sync(cast(FilterKind, args.kind), args.source_id, args.date_from, args.date_to))


async def _sync(kind: FilterKind, source_id: int, date_from: date, date_to: date) -> None:
    """Прочитать источник и сохранить один снимок в локальной базе."""
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    engine = create_async_engine(local_dsn)
    client = TandemClient()
    source = ScheduleSourceMonitor(client, engine)
    redis = create_schedule_cache_redis()
    try:
        await source.connect()
        sessions = async_sessionmaker(
            engine.execution_options(schema_translate_map={"education": settings.schedule_db_schema}),
            expire_on_commit=False,
        )
        async with sessions() as session:
            snapshot_id = await sync_schedule_snapshot(
                TandemScheduleReader(source),
                session,
                kind,
                source_id,
                date_from,
                date_to,
                cache=ScheduleCache(redis),
            )
        await source.completed()
        print(f"Снимок сохранён: {snapshot_id}")
    finally:
        await redis.aclose()
        await client.close()
        await engine.dispose()


if __name__ == "__main__":
    main()
