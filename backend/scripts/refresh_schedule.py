"""Периодическое обновление актуальных снимков расписания в БД ЛКС."""

import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from time import monotonic

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.core.schedule_cache import ScheduleCache, create_schedule_cache_redis
from app.core.schedule_source_status_store import SNAPSHOT_STATUS_KEY, RedisScheduleSourceStatusStore
from app.models.schedule_snapshot import ActiveScheduleSnapshot, ScheduleSnapshot
from app.services.bell_schedule_service import BellCache
from app.services.bell_sync import sync_bells
from app.services.schedule_source_monitor import ScheduleSourceMonitor
from app.services.snapshot_sync import sync_all_schedule_snapshot, sync_schedule_snapshot
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import TandemScheduleReader
from scripts._common import validate_lks_write_dsn

logger = get_logger(__name__)


class _RefreshPool:
    """Единый пул Тандема для одновременно работающих циклов одного процесса."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._client: TandemClient | None = None
        self._users = 0

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[TandemClient]:
        """Закрыть пул только после выхода последнего загрузчика."""
        async with self._lock:
            if self._client is None:
                self._client = TandemClient()
            self._users += 1
            client = self._client
        try:
            yield client
        finally:
            async with self._lock:
                self._users -= 1
                if not self._users:
                    self._client = None
                    await client.close()


_pool = _RefreshPool()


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


def _student_period(scope: str) -> tuple[int, date, date] | None:
    """Извлечь ID и период уже опубликованного личного расписания."""
    parts = scope.split(":")
    if len(parts) != 4 or parts[0] != "student":
        return None
    source_id = parts[1]
    if (
        not source_id.isascii()
        or not source_id.isdecimal()
        or len(source_id) > 19
        or not 0 < int(source_id) < 2**63
        or str(int(source_id)) != source_id
    ):
        return None
    period = _period(f"all:{parts[2]}:{parts[3]}")
    return (int(source_id), *period) if period is not None else None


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
    async with _pool.acquire() as client:
        return await _refresh_schedule(client)


async def _refresh_schedule(client: TandemClient) -> int:
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    engine = create_async_engine(local_dsn)
    source = ScheduleSourceMonitor(client, engine)
    redis = create_schedule_cache_redis()
    cache = ScheduleCache(redis)
    attempted_at = datetime.now(UTC)
    status = RedisScheduleSourceStatusStore(redis, key=SNAPSHOT_STATUS_KEY, attempted_at=attempted_at)
    try:
        await status.record_attempt(attempted_at)
        sessions = async_sessionmaker(
            engine.execution_options(schema_translate_map={"education": settings.schedule_db_schema}),
            expire_on_commit=False,
        )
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
        await source.connect()
        reader = TandemScheduleReader(source)
        bounds = await reader.fetch_bounds()
        if bounds is not None and bounds[1] >= cutoff:
            first_day, last_day = bounds
            cursor = max(first_day, cutoff)
            missing = []
            for first, last in periods:
                if first > cursor:
                    missing.extend(
                        _split_periods(
                            cursor, min(first - timedelta(days=1), last_day), settings.allowed_period_days
                        )
                    )
                cursor = max(cursor, last + timedelta(days=1))
            if cursor <= last_day:
                missing.extend(_split_periods(cursor, last_day, settings.allowed_period_days))
            periods = sorted(set(periods + missing))
        personal_periods = sorted(
            {personal for scope in scopes if (personal := _student_period(scope)) and personal[2] >= cutoff}
        )
        if not periods and not personal_periods:
            await source.completed()
            logger.info("schedule_refresh_no_bounds")
            return 0
        for first, last in periods:
            async with sessions() as session:
                await sync_all_schedule_snapshot(
                    reader, session, first, last, cache=cache, status_store=status
                )
        personal_count = 0
        for student_id, first, last in personal_periods:
            try:
                async with sessions() as session:
                    await sync_schedule_snapshot(
                        reader, session, "student", student_id, first, last, cache=cache
                    )
            except Exception as exc:
                logger.warning("schedule_student_refresh_failed", error_type=type(exc).__name__)
            else:
                personal_count += 1
        async with sessions() as session, session.begin():
            await delete_old_snapshots(session, datetime.now(UTC) - timedelta(days=7))
        await source.completed()
        return len(periods) + personal_count
    except BaseException:
        await asyncio.shield(
            status.record_failure(datetime.now(UTC), "Синхронизация общего расписания не завершена")
        )
        raise
    finally:
        await redis.aclose()
        await engine.dispose()


async def refresh_bells_once() -> None:
    """Синхронизировать справочник отдельно от учебных периодов и состояния занятий."""
    engine = create_async_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    redis = create_schedule_cache_redis()
    try:
        async with _pool.acquire() as client:
            await sync_bells(client, async_sessionmaker(engine), BellCache(redis))
    finally:
        await redis.aclose()
        await engine.dispose()


async def _refresh_bells(interval: int) -> None:
    while True:
        started = monotonic()
        try:
            await refresh_bells_once()
        except Exception as exc:
            logger.warning("bell_sync_failed", error_type=type(exc).__name__)
        await asyncio.sleep(max(0, interval - (monotonic() - started)))


async def run_forever(interval: int) -> None:
    """Повторять обновление через заданный интервал в секундах."""
    if interval < 60:
        raise ValueError("Интервал должен быть не меньше 60 секунд")
    async with asyncio.TaskGroup() as tasks:
        if settings.tandem_mode == "snapshot":
            tasks.create_task(_refresh_bells(max(300, min(900, interval))))
        await _refresh_lessons(interval)


async def _refresh_lessons(interval: int) -> None:
    while True:
        started = monotonic()
        try:
            count = await refresh_schedule_once()
            logger.info("schedule_refresh_completed", periods_count=count)
        except Exception as exc:
            logger.warning("schedule_refresh_failed", error_type=type(exc).__name__)
        elapsed = monotonic() - started
        if elapsed >= interval:
            logger.warning("schedule_refresh_interval_exceeded", elapsed_seconds=elapsed)
        await asyncio.sleep(max(0, interval - elapsed))


def main() -> None:
    """Запустить периодическое обновление расписания."""
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(description="Обновлять локальные снимки расписания")
    parser.add_argument("--interval", type=int, default=900, help="интервал после обновления, секунды")
    parser.add_argument("--bells-once", action="store_true", help="однократно загрузить только сетки звонков")
    args = parser.parse_args()
    if args.bells_once:
        try:
            asyncio.run(refresh_bells_once())
        except Exception as exc:
            logger.error("bell_sync_failed", error_type=type(exc).__name__)
            raise SystemExit(1) from None
    else:
        asyncio.run(run_forever(args.interval))


if __name__ == "__main__":
    main()
