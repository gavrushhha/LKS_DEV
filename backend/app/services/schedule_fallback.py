"""Возврат сохранённого расписания при недоступности источника."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.schemas.schedule import ScheduleList
from app.services.schedule_circuit_breaker import SOURCE_UNAVAILABLE_ERRORS, ScheduleCircuitBreaker

logger = get_logger(__name__)


@dataclass(frozen=True)
class ScheduleReadResult:
    """Расписание и признак того, что оно взято из последней удачной выборки."""

    schedule: ScheduleList
    is_stale: bool
    from_parent_scope: bool = False
    cache_status: Literal["hit", "miss", "stale", "unknown"] = "unknown"


def from_snapshot_or_raise(snapshot: ScheduleList | None) -> ScheduleReadResult:
    """Вернуть сохранённую выборку или сообщить о недоступности расписания."""
    if snapshot is None:
        raise ApiError(
            status_code=503,
            code="schedule_source_unavailable",
            title="Источник расписания недоступен",
            detail="Не удалось прочитать расписание, а для этого запроса нет сохранённой копии.",
        )

    return ScheduleReadResult(schedule=snapshot, is_stale=True)


class ScheduleSnapshotStore(Protocol):
    """Хранилище последних удачных выборок расписания."""

    async def load(self, cache_key: str) -> ScheduleList | None:
        """Вернуть сохранённую выборку по ключу запроса."""
        ...

    async def save(self, cache_key: str, schedule: ScheduleList) -> None:
        """Сохранить удачную выборку по ключу запроса."""
        ...


async def read_schedule_with_fallback(
    cache_key: str | None,
    read_source: Callable[[], Awaitable[ScheduleList]],
    snapshots: ScheduleSnapshotStore,
    breaker: ScheduleCircuitBreaker,
) -> ScheduleReadResult:
    """Прочитать расписание из источника и вернуть снимок при сбое связи."""
    try:
        schedule = await breaker.read(read_source)
    except SOURCE_UNAVAILABLE_ERRORS as exc:
        logger.warning("schedule_fallback_to_snapshot", error_type=type(exc).__name__)
        snapshot = await snapshots.load(cache_key) if cache_key is not None else None
        return from_snapshot_or_raise(snapshot)
    except ApiError as exc:
        if exc.status_code != 503 or exc.code != "schedule_snapshot_missing":
            raise
        # Отсутствие покрытия одной выборки не означает сбой подключения ко всей БД.
        logger.warning("schedule_fallback_to_snapshot", error_type=exc.code)
        snapshot = await snapshots.load(cache_key) if cache_key is not None else None
        return from_snapshot_or_raise(snapshot)

    if cache_key is not None:
        await snapshots.save(cache_key, schedule)
    return ScheduleReadResult(schedule=schedule, is_stale=False)
