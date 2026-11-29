"""Чтение расписания: свежий кэш → источник → заполнение кэша."""

from datetime import date
from typing import Literal, Protocol

from app.core.schedule_cache import ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key
from app.schemas.schedule import ScheduleList


class ScheduleSource(Protocol):
    """Контракт источника отфильтрованной страницы расписания."""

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
    ) -> ScheduleList:
        """Получить страницу занятий из источника."""
        ...


class ScheduleService:
    """Сервис кэширования страниц расписания с явной областью доступа."""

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
    ) -> ScheduleList:
        """Получить разрешённую вызывающим кодом выборку из кэша либо источника."""
        key = build_schedule_cache_key(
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
        )
        revision = await self._cache.get_revision()
        cached = await self._cache.get(key, revision) if revision is not None else None
        if cached is not None:
            return cached
        result = await self._source.fetch(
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
        )
        if revision is not None:
            await self._cache.set(key, result, self._ttl_seconds, revision=revision)
        return result
