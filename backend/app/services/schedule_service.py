"""Чтение расписания: кэш → источник (ТЗ, 5.5)."""

from datetime import date
from functools import partial

from app.core.deps import User
from app.schemas.schedule import ScheduleList
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_fallback import (
    ScheduleReadResult,
    ScheduleSnapshotStore,
    read_schedule_with_fallback,
)


class ScheduleService:
    """Слой чтения расписания. Реальная реализация — задачи T2/T3/T4."""

    async def get_schedule(
        self,
        *,
        user: User,
        date_from: date,
        date_to: date,
        cache_key: str | None,
        snapshots: ScheduleSnapshotStore,
        breaker: ScheduleCircuitBreaker,
    ) -> ScheduleReadResult:
        """Читает расписание с резервной копией на случай сбоя Тандема."""
        # TODO(T4.1): проверить обязательные фильтры и период (<=92 дней)
        # TODO(T3.1): при попадании в свежий кэш вернуть результат до обращения к источнику.
        return await read_schedule_with_fallback(
            cache_key, partial(self._read_source, user, date_from, date_to), snapshots, breaker
        )

    async def _read_source(self, user: User, date_from: date, date_to: date) -> ScheduleList:
        # TODO(T2.3): SELECT к реплике Тандема через app/source/tandem/queries.py
        return ScheduleList()
