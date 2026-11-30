"""Чтение расписания: свежий кэш, источник Т2 и резервная копия."""

import hashlib
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Literal, Protocol

from app.core.deps import User
from app.core.errors import ApiError
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key, build_schedule_entry_cache_key
from app.core.schedule_sort import DEFAULT_SCHEDULE_SORT, parse_schedule_sort
from app.schemas.schedule import ScheduleEntry, ScheduleList
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_fallback import (
    ScheduleReadResult,
    ScheduleSnapshotStore,
    read_schedule_with_fallback,
)


class ScheduleSource(Protocol):
    """Контракт источника отфильтрованной страницы расписания."""

    async def room_exists(self, room_id: str) -> bool:
        """Проверить аудиторию до расчёта занятых и свободных пар."""
        ...

    async def fetch_entry(self, entry_id: str, *, user: User | None = None) -> ScheduleList:
        """Получить карточку или пустую выборку с временем публикации источника."""
        ...

    async def fetch(
        self,
        *,
        date_from: date,
        date_to: date,
        group_id: str | None = None,
        teacher_id: str | None = None,
        room_id: str | None = None,
        student_id: str | None = None,
        lesson_type: str | None = None,
        include_cancelled: bool = False,
        limit: int = 50,
        cursor: str | None = None,
        sort: str = DEFAULT_SCHEDULE_SORT,
    ) -> ScheduleList:
        """Получить страницу занятий из источника."""
        ...


class ScheduleService:
    """Кэширование расписания и получение резервной копии при сбое источника."""

    def __init__(
        self,
        source: ScheduleSource,
        cache: ScheduleCache,
        ttl_seconds: int = 60,
        *,
        access_scope: str = "dev:mock:all:v1",
    ) -> None:
        """Принять источник и кэш через зависимости приложения."""
        if not 1 <= ttl_seconds <= 60:
            raise ValueError("TTL расписания должен быть от 1 до 60 секунд")
        self._source = source
        self._cache = cache
        self._ttl_seconds = ttl_seconds
        self.access_scope = access_scope

    async def get_schedule(
        self,
        *,
        user_id: str,
        roles: tuple[str, ...],
        access_scope: str,
        date_from: date,
        date_to: date,
        group_id: str | None = None,
        teacher_id: str | None = None,
        room_id: str | None = None,
        student_id: str | None = None,
        lesson_type: str | None = None,
        include_cancelled: bool = False,
        view: Literal["flat", "by_day"] = "flat",
        limit: int = 50,
        cursor: str | None = None,
        sort: str = DEFAULT_SCHEDULE_SORT,
    ) -> ScheduleList:
        """Получить расписание без изменения интерфейса вызовов Т3.1."""
        result = await self.read_schedule(
            user_id=user_id,
            roles=roles,
            access_scope=access_scope,
            date_from=date_from,
            date_to=date_to,
            group_id=group_id,
            teacher_id=teacher_id,
            room_id=room_id,
            student_id=student_id,
            lesson_type=lesson_type,
            include_cancelled=include_cancelled,
            view=view,
            limit=limit,
            cursor=cursor,
            sort=sort,
        )
        return result.schedule

    async def read_schedule(
        self,
        *,
        user_id: str,
        roles: tuple[str, ...],
        access_scope: str,
        date_from: date,
        date_to: date,
        group_id: str | None = None,
        teacher_id: str | None = None,
        room_id: str | None = None,
        student_id: str | None = None,
        lesson_type: str | None = None,
        include_cancelled: bool = False,
        view: Literal["flat", "by_day"] = "flat",
        limit: int = 50,
        cursor: str | None = None,
        sort: str = DEFAULT_SCHEDULE_SORT,
        snapshots: ScheduleSnapshotStore | None = None,
        breaker: ScheduleCircuitBreaker | None = None,
    ) -> ScheduleReadResult:
        """Получить расписание и признак использования резервной копии."""
        if (snapshots is None) != (breaker is None):
            raise ValueError("Хранилище резервных копий и circuit breaker передаются вместе")
        parse_schedule_sort(sort)

        key = build_schedule_cache_key(
            access_scope=access_scope,
            date_from=date_from,
            date_to=date_to,
            group_id=group_id,
            teacher_id=teacher_id,
            room_id=room_id,
            student_id=student_id,
            lesson_type=lesson_type,
            include_cancelled=include_cancelled,
            view=view,
            limit=limit,
            cursor=cursor,
            sort=sort,
        )

        async def read_source() -> ScheduleList:
            """Прочитать страницу Т2 с заданными фильтрами."""
            return await self._source.fetch(
                date_from=date_from,
                date_to=date_to,
                group_id=group_id,
                teacher_id=teacher_id,
                room_id=room_id,
                student_id=student_id,
                lesson_type=lesson_type,
                include_cancelled=include_cancelled,
                limit=limit,
                cursor=cursor,
                sort=sort,
            )

        return await self._read_cached(key, read_source, snapshots, breaker)

    async def read_entry(
        self,
        entry_id: str,
        *,
        user: User | None = None,
        snapshots: ScheduleSnapshotStore | None = None,
        breaker: ScheduleCircuitBreaker | None = None,
    ) -> ScheduleReadResult:
        """Прочитать одно занятие с общими кэшем, инвалидацией и резервной копией Т3."""
        if not 1 <= len(entry_id) <= 64:
            raise ValueError("Длина идентификатора занятия должна быть от 1 до 64 символов")
        scope = self.access_scope
        if user is not None:
            scope += ":user:v2:" + hashlib.sha256(repr(user).encode()).hexdigest()
        key = build_schedule_entry_cache_key(access_scope=scope, entry_id=entry_id)

        async def read_source() -> ScheduleList:
            """Прочитать карточку по исходному ID без преобразования."""
            return (
                await self._source.fetch_entry(entry_id, user=user)
                if user
                else await self._source.fetch_entry(entry_id)
            )

        return await self._read_cached(key, read_source, snapshots, breaker)

    async def read_occupancy(
        self,
        room_id: str,
        day: date,
        *,
        snapshots: ScheduleSnapshotStore | None = None,
        breaker: ScheduleCircuitBreaker | None = None,
    ) -> ScheduleReadResult:
        """Прочитать все страницы аудитории за день в одну кэшируемую выборку."""
        key = (
            "schedule:v1:"
            + hashlib.sha256(
                repr(("occupancy:v2", self.access_scope, room_id, day.isoformat())).encode()
            ).hexdigest()
        )

        async def read_source() -> ScheduleList:
            """Собрать страницы одной версии до вычисления свободных пар."""
            if not await self._source.room_exists(room_id):
                raise ApiError(404, "not_found", "Аудитория не найдена")
            items: list[ScheduleEntry] = []
            cursor = None
            seen: set[str] = set()
            publications = []
            for _ in range(100):
                page = await self._source.fetch(
                    date_from=day, date_to=day, room_id=room_id, limit=200, cursor=cursor
                )
                items.extend(item for item in page.items if not item.is_cancelled)
                if page.data_as_of is not None:
                    publications.append(page.data_as_of)
                cursor = page.meta.next_cursor
                if cursor is None:
                    return ScheduleList(items=items, data_as_of=min(publications) if publications else None)
                if cursor in seen:
                    break
                seen.add(cursor)
            raise ApiError(503, "schedule_data_incomplete", "Не удалось прочитать все занятия аудитории")

        return await self._read_cached(key, read_source, snapshots, breaker)

    async def _read_cached(
        self,
        key: str,
        fetch: Callable[[], Awaitable[ScheduleList]],
        snapshots: ScheduleSnapshotStore | None,
        breaker: ScheduleCircuitBreaker | None,
    ) -> ScheduleReadResult:
        if (snapshots is None) != (breaker is None):
            raise ValueError("Хранилище резервных копий и circuit breaker передаются вместе")
        revision = await self._cache.get_revision()
        cached = await self._cache.get(key, revision) if revision is not None else None
        if cached is not None:
            return ScheduleReadResult(schedule=cached, is_stale=False)

        async def read_source() -> ScheduleList:
            """Передать сбой подключения механизму резервирования Т3.3."""
            try:
                return await fetch()
            except ApiError as exc:
                if (
                    snapshots is not None
                    and exc.status_code == 503
                    and exc.code == "schedule_source_unavailable"
                ):
                    raise ConnectionError("Источник расписания недоступен") from exc
                raise

        if snapshots is not None and breaker is not None:
            result = await read_schedule_with_fallback(key, read_source, snapshots, breaker)
        else:
            result = ScheduleReadResult(
                schedule=await read_source(),
                is_stale=False,
            )

        if not result.is_stale and revision is not None:
            await self._cache.set(
                key,
                result.schedule,
                self._ttl_seconds,
                revision=revision,
            )

        return result
