"""Атомарная синхронизация каталога звонков без изменений записей занятий."""

from datetime import UTC, datetime
from typing import Any, NoReturn
from uuid import uuid4

from redis.exceptions import RedisError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.schedule_snapshot import BellCatalog
from app.schemas.schedule import BellPair, BellSchedule
from app.services.bell_schedule_service import BellCache, BellScheduleResult
from app.source.tandem.client import TandemClient
from app.source.tandem.queries import BELL_SCHEDULES

logger = get_logger(__name__)


def _reject(schedule_id: int, number: int | None, reason: str) -> NoReturn:
    logger.warning("bell_schedule_invalid", bell_schedule_id=schedule_id, pair_number=number, reason=reason)
    raise ValueError("Некорректные данные звонковой сетки")


def _time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def build_catalog(rows: list[dict[str, Any]]) -> list[BellSchedule]:
    """Собрать полные сетки, отклоняя весь снимок при конфликте или ошибке интервала."""
    names: dict[int, str] = {}
    pairs: dict[int, dict[int, BellPair]] = {}
    for row in rows:
        key, number = row["id"], row["number_p"]
        if type(key) is not int or not 0 < key < 2**63:
            _reject(key, number, "invalid_id")
        names[key] = row["title_p"] or ""
        grid = pairs.setdefault(key, {})
        if row["schedule_id"] is None:
            # LEFT JOIN без записи звонков, включая сетки без занятий.
            continue
        if type(number) is not int or not 1 <= number <= 10:
            _reject(key, number, "invalid_number")
        start, end = row["starttime_p"], row["endtime_p"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end < 1440:
            _reject(key, number, "invalid_time")
        pair = BellPair(number=number, starts_at=_time(start), ends_at=_time(end))
        if grid.setdefault(number, pair) != pair:
            _reject(key, number, "conflicting_intervals")
    return [
        BellSchedule(id=str(key), name=names[key], pairs=[pairs[key][n] for n in sorted(pairs[key])])
        for key in sorted(pairs)
    ]


async def sync_bells(
    client: TandemClient, sessions: async_sessionmaker[AsyncSession], cache: BellCache
) -> None:
    """Обновить каталог целиком либо сохранить предыдущие данные с признаком сбоя."""
    logger.info("bell_sync_started")
    error = None
    async with sessions() as db, db.begin():
        await db.execute(
            insert(BellCatalog)
            .values(id=1, revision=uuid4(), failed=True, schedules=[])
            .on_conflict_do_nothing()
        )
        # Сериализуем загрузчики до чтения источника, не блокируя обычные SELECT.
        row = await db.get_one(BellCatalog, 1, with_for_update=True)
        revision = uuid4()
        try:
            await client.connect()
            catalog = build_catalog(await client.fetch(BELL_SCHEDULES))
        except Exception as exc:
            error = exc

        # Без подтверждения смены поколения нельзя исключить выдачу отключённой сетки.
        try:
            await cache.invalidate(revision)
        except RedisError as exc:
            error = error or exc
        else:
            row.revision = revision
        row.failed = error is not None
        if not row.failed:
            row.schedules = [item.model_dump() for item in catalog]
            row.published_at = datetime.now(UTC)
        result = BellScheduleResult.from_catalog(row) if row.published_at else None
    if result is not None:
        await cache.save(result)
    if error is not None:
        raise error
    logger.info("bell_sync_completed", schedules_count=len(catalog))
