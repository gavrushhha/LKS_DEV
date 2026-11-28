"""Загрузка всей актуальной версии расписания в БД ЛКС."""

import asyncio
from datetime import timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.services.snapshot_sync import sync_all_schedule_snapshot
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import TandemScheduleReader


async def _sync() -> None:
    """Загрузить все занятия источника последовательными периодами."""
    engine = create_async_engine(settings.lks_db_dsn.get_secret_value())
    client = TandemClient()
    try:
        await client.connect()
        reader = TandemScheduleReader(client)
        bounds = await reader.fetch_bounds()
        if bounds is None:
            raise ValueError("В источнике нет актуального расписания")
        first_day, day = bounds
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            while day >= first_day:
                start = max(day - timedelta(days=settings.allowed_period_days - 1), first_day)
                snapshot = await sync_all_schedule_snapshot(reader, session, start, day)
                print(f"Период {start} — {day}: снимок {snapshot}", flush=True)
                day = start - timedelta(days=1)
    finally:
        await client.close()
        await engine.dispose()


def main() -> None:
    """Запустить загрузку расписания из командной строки."""
    asyncio.run(_sync())


if __name__ == "__main__":
    main()
