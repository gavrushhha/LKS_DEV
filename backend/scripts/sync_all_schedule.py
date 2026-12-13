"""Загрузка всей актуальной версии расписания в БД ЛКС."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging
from app.core.schedule_cache import ScheduleCache, create_schedule_cache_redis
from app.core.schedule_source_status_store import SNAPSHOT_STATUS_KEY, RedisScheduleSourceStatusStore
from app.models.schedule_snapshot import ActiveScheduleSnapshot, ScheduleSnapshot
from app.services.schedule_source_monitor import ScheduleSourceMonitor
from app.services.snapshot_sync import sync_all_schedule_snapshot
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import TandemScheduleReader
from scripts._common import validate_lks_write_dsn


async def _sync(*, resume: bool = False) -> None:
    """Загрузить все занятия источника последовательными периодами."""
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    engine = create_async_engine(local_dsn)
    client = TandemClient()
    source = ScheduleSourceMonitor(client, engine)
    redis = create_schedule_cache_redis()
    cache = ScheduleCache(redis)
    attempted_at = datetime.now(UTC)
    status = RedisScheduleSourceStatusStore(redis, key=SNAPSHOT_STATUS_KEY, attempted_at=attempted_at)
    try:
        await status.record_attempt(attempted_at)
        await source.connect()
        reader = TandemScheduleReader(source)
        bounds = await reader.fetch_bounds()
        if bounds is None:
            await source.completed()
            raise ValueError("В источнике нет актуального расписания")
        first_day, day = bounds
        sessions = async_sessionmaker(
            engine.execution_options(schema_translate_map={"education": settings.schedule_db_schema}),
            expire_on_commit=False,
        )
        while day >= first_day:
            start = max(day - timedelta(days=settings.allowed_period_days - 1), first_day)
            scope = f"all:{start.isoformat()}:{day.isoformat()}"
            # Для каждого периода открываем отдельную сессию, чтобы не держать соединение на весь цикл.
            async with sessions() as session:
                existing = None
                if resume:
                    async with session.begin():
                        existing = await session.scalar(
                            select(ScheduleSnapshot.id)
                            .join(
                                ActiveScheduleSnapshot,
                                ActiveScheduleSnapshot.snapshot_id == ScheduleSnapshot.id,
                            )
                            .where(
                                ActiveScheduleSnapshot.scope == scope,
                                ScheduleSnapshot.scope == scope,
                                ScheduleSnapshot.status == "ready",
                                ScheduleSnapshot.completed_at.is_not(None),
                            )
                        )
                if existing is not None:
                    print(f"Период {start} — {day}: уже загружен", flush=True)
                else:
                    snapshot = await sync_all_schedule_snapshot(
                        reader, session, start, day, cache=cache, status_store=status
                    )
                    print(f"Период {start} — {day}: снимок {snapshot}", flush=True)
            day = start - timedelta(days=1)
        await source.completed()
    except BaseException:
        await asyncio.shield(
            status.record_failure(datetime.now(UTC), "Синхронизация общего расписания не завершена")
        )
        raise
    finally:
        await redis.aclose()
        await client.close()
        await engine.dispose()


def main() -> None:
    """Запустить загрузку расписания из командной строки."""
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(description="Загрузить актуальное расписание Тандема")
    parser.add_argument("--resume", action="store_true", help="пропустить готовые периоды после прерывания")
    args = parser.parse_args()
    asyncio.run(_sync(resume=args.resume))


if __name__ == "__main__":
    main()
