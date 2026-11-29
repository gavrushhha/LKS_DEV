"""Периодическое обновление актуальных снимков расписания в БД ЛКС."""

import argparse
import asyncio
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.models.schedule_snapshot import ActiveScheduleSnapshot, ScheduleSnapshot
from app.services.snapshot_sync import sync_all_schedule_snapshot
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import TandemScheduleReader
from scripts._common import validate_lks_write_dsn

logger = get_logger(__name__)


async def delete_old_snapshots(session: AsyncSession, cutoff: datetime) -> None:
    """Удалить неактивные устаревшие снимки со статусом ready, failed и зависшие loading до cutoff."""
    active = exists(select(1).where(ActiveScheduleSnapshot.snapshot_id == ScheduleSnapshot.id))
    await session.execute(
        delete(ScheduleSnapshot).where(
            or_(
                and_(ScheduleSnapshot.status == "ready", ScheduleSnapshot.completed_at < cutoff),
                and_(ScheduleSnapshot.status == "failed", ScheduleSnapshot.started_at < cutoff),
                and_(ScheduleSnapshot.status == "loading", ScheduleSnapshot.started_at < cutoff),
            ),
            ~active,
        )
    )


def _period(scope: str) -> tuple[date, date] | None:
    """Извлечь даты полного снимка из его области."""
    parts = scope.split(":")
    if len(parts) != 3 or parts[0] != "all":
        return None
    try:
        first, last = date.fromisoformat(parts[1]), date.fromisoformat(parts[2])
    except ValueError:
        return None
    if first > last or (last - first).days >= settings.allowed_period_days:
        return None
    return first, last


def _split_periods(start_day: date, end_day: date, max_days: int) -> list[tuple[date, date]]:
    """Разбить диапазон дат на последовательные периоды допустимой длины."""
    periods: list[tuple[date, date]] = []
    day = start_day
    while day <= end_day:
        period_end = min(day + timedelta(days=max_days - 1), end_day)
        periods.append((day, period_end))
        day = period_end + timedelta(days=1)
    return periods


async def refresh_schedule_once() -> int:
    """Обновить текущие и будущие опубликованные снимки в локальной БД."""
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    engine = create_async_engine(local_dsn)
    client = TandemClient()
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            result = await session.execute(
                select(ActiveScheduleSnapshot.scope)
                .join(ScheduleSnapshot, ScheduleSnapshot.id == ActiveScheduleSnapshot.snapshot_id)
                .where(ScheduleSnapshot.status == "ready", ScheduleSnapshot.completed_at.is_not(None))
            )
            scopes = list(result.scalars())
        # Один день запаса учитывает различие часовых поясов приложения и Тандема.
        cutoff = datetime.now(UTC).date() - timedelta(days=1)
        periods = sorted({period for scope in scopes if (period := _period(scope)) and period[1] >= cutoff})
        await client.connect()
        reader = TandemScheduleReader(client)
        if not periods:
            # При чистом старте без готовых снимков инициализируем текущие и будущие периоды из Тандема.
            bounds = await reader.fetch_bounds()
            if bounds is None or bounds[1] < cutoff:
                logger.info("schedule_refresh_no_bounds")
                return 0
            first_day, last_day = bounds
            periods = _split_periods(max(first_day, cutoff), last_day, settings.allowed_period_days)
            logger.info("schedule_refresh_bootstrap", periods_count=len(periods))
        for first, last in periods:
            async with sessions() as session:
                await sync_all_schedule_snapshot(reader, session, first, last)
        async with sessions() as session, session.begin():
            await delete_old_snapshots(session, datetime.now(UTC) - timedelta(days=7))
        return len(periods)
    finally:
        await client.close()
        await engine.dispose()


async def run_forever(interval: int) -> None:
    """Повторять обновление через заданный интервал в секундах."""
    if interval < 60:
        raise ValueError("Интервал должен быть не меньше 60 секунд")
    while True:
        try:
            count = await refresh_schedule_once()
            logger.info("schedule_refresh_completed", periods_count=count)
        except Exception as exc:
            logger.warning("schedule_refresh_failed", error_type=type(exc).__name__)
        await asyncio.sleep(interval)


def main() -> None:
    """Запустить периодическое обновление расписания."""
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(description="Обновлять локальные снимки расписания")
    parser.add_argument("--interval", type=int, default=3600, help="интервал после обновления, секунды")
    args = parser.parse_args()
    asyncio.run(run_forever(args.interval))


if __name__ == "__main__":
    main()
