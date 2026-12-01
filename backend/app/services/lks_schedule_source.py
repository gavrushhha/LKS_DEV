"""Преобразование локальных снимков Т2 в формат API расписания."""

import asyncio
import base64
import hashlib
import json
from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, StrictInt, StrictStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.core.schedule_sort import DEFAULT_SCHEDULE_SORT, parse_schedule_sort
from app.models.schedule_snapshot import SnapshotScheduleEntry
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.common import PageMeta, Ref
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceInfo
from app.services.snapshot_read import SnapshotEntryLink

logger = get_logger(__name__)


class _Cursor(BaseModel):
    """Версия снимка, позиция и параметры выборки одной страницы."""

    snapshot_id: UUID
    snapshot_ids: tuple[UUID, ...] = ()
    coverage: StrictStr | None = None
    day: date
    pair_number: StrictInt
    entry_id: StrictStr
    selection: StrictStr


def _decode_cursor(value: str, selection: str) -> _Cursor:
    """Проверить непрозрачный курсор и его принадлежность выборке."""
    try:
        if not value or len(value) > 2048:
            raise ValueError("Некорректная длина курсора")
        payload = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        cursor = _Cursor.model_validate_json(payload, strict=True)
        if cursor.selection != selection or not 0 < len(cursor.entry_id) <= 64:
            raise ValueError("Курсор другой выборки")
        return cursor
    except (ValueError, ValidationError) as exc:
        raise ValueError("Курсор не принадлежит этой выборке расписания") from exc


def _is_source_id(value: str) -> bool:
    """Проверить исходный положительный числовой идентификатор Т2."""
    return value.isascii() and value.isdecimal() and 0 < int(value) < 2**63 and str(int(value)) == value


def _time(minutes: int | None) -> str | None:
    """Преобразовать подтверждённые минуты от полуночи во время занятия."""
    if minutes is not None and not 0 <= minutes < 1440:
        raise ApiError(503, "schedule_data_incomplete", "Некорректное время занятия в снимке")
    return None if minutes is None else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _link_sort_key(link: SnapshotEntryLink) -> tuple[int, int, str]:
    """Упорядочить связи занятия детерминированно по числовому или строковому ID."""
    if link.source_id.isascii() and link.source_id.isdecimal():
        return (0, int(link.source_id), link.source_id)
    return (1, 0, link.source_id)


def _reference(links: list[SnapshotEntryLink], kind: str, selected_id: str | None = None) -> Ref | None:
    """Вернуть детерминированную ссылку на связанный объект или объединённое представление."""
    matches = [link for link in links if link.kind == kind]
    if selected_id is not None:
        matches = [link for link in matches if link.source_id == selected_id]
    if not matches:
        return None
    unique_by_id: dict[str, SnapshotEntryLink] = {}
    for item in sorted(matches, key=_link_sort_key):
        unique_by_id.setdefault(item.source_id, item)
    ordered = list(unique_by_id.values())
    primary = ordered[0]
    if len(ordered) == 1:
        return Ref(id=primary.source_id, name=primary.name or f"ID {primary.source_id}")
    names = [item.name or f"ID {item.source_id}" for item in ordered]
    return Ref(id=primary.source_id, name=", ".join(names))


def _entry(
    row: SnapshotScheduleEntry,
    links: list[SnapshotEntryLink],
    fetched_at: datetime,
    group_id: str | None,
    teacher_id: str | None,
    room_id: str | None,
) -> ScheduleEntry:
    """Собрать ответ только из подтверждённых полей Т2."""
    # По контракту OpenAPI (ScheduleEntry) week_parity и pair_number (1..10) обязательны;
    # не выдумываем отсутствующие в Т2 значения, а возвращаем явную ошибку неполноты данных.
    parity: Literal["odd", "even", "every"]
    if row.week_parity == "odd":
        parity = "odd"
    elif row.week_parity == "even":
        parity = "even"
    elif row.week_parity == "every":
        parity = "every"
    else:
        logger.warning(
            "schedule_entry_data_incomplete",
            entry_id=row.source_id,
            field="week_parity",
            value=row.week_parity,
        )
        raise ApiError(503, "schedule_data_incomplete", "В Т2 не определено чередование недель занятия")
    if row.pair_number is None or not 1 <= row.pair_number <= 10:
        logger.warning(
            "schedule_entry_data_incomplete",
            entry_id=row.source_id,
            field="pair_number",
            value=row.pair_number,
        )
        raise ApiError(503, "schedule_data_incomplete", "В Т2 не определён допустимый номер пары")
    starts_at = _time(row.start_minutes)
    ends_at = _time(row.end_minutes)
    if starts_at is not None and ends_at is not None and starts_at >= ends_at:
        raise ApiError(503, "schedule_data_incomplete", "Окончание занятия должно быть позже начала")
    return ScheduleEntry(
        id=row.source_id,
        date=row.lesson_date,
        pair_number=row.pair_number,
        starts_at=starts_at,
        ends_at=ends_at,
        week_parity=parity,
        lesson_type=row.lesson_type,
        discipline=_reference(links, "discipline"),
        group=_reference(links, "academic_group", group_id),
        teacher=_reference(links, "teacher", teacher_id),
        room=_reference(links, "room", room_id),
        # По правилу Т2 отменённые занятия удаляются из актуального расписания.
        is_cancelled=False,
        source=SourceInfo(system="tandem", updated_at=row.source_updated_at, fetched_at=fetched_at),
    )


class LksScheduleSource:
    """Источник API на основе опубликованных снимков Т2 в БД ЛКС."""

    def __init__(self, repository: ScheduleRepository) -> None:
        """Принять репозиторий общего пула БД ЛКС."""
        self._repository = repository

    async def room_exists(self, room_id: str) -> bool:
        """Проверить аудиторию, не превращая отказ базы в ответ «не найдена»."""
        if not _is_source_id(room_id):
            raise ValueError("Для Т2 нужен исходный числовой ID, а не UUID заглушки")
        try:
            async with asyncio.timeout(settings.schedule_source_timeout_seconds):
                return await self._repository.room_exists(room_id)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("schedule_lks_room_read_failed", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "БД ЛКС недоступна") from exc

    async def fetch_entry(self, entry_id: str, *, user: User | None = None) -> ScheduleList:
        """Получить одно занятие и время публикации через штатный маппинг Т2."""
        try:
            async with asyncio.timeout(settings.schedule_source_timeout_seconds):
                page = (
                    await self._repository.read_entry(entry_id, user=user)
                    if user
                    else await self._repository.read_entry(entry_id)
                )
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("schedule_lks_entry_read_failed", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "БД ЛКС недоступна") from exc
        if page is None:
            raise ApiError(503, "schedule_snapshot_missing", "В БД ЛКС ещё нет опубликованного снимка")
        fetched_at = datetime.now(UTC)
        group_id = None
        teacher_id = None
        if user is not None:
            if {"student", "curator"}.intersection(user.roles):
                group_id = next(
                    (
                        link.source_id
                        for link in page.links
                        if link.kind == "academic_group" and link.source_id in user.schedule_group_ids
                    ),
                    None,
                )
            if "teacher" in user.roles and user.schedule_teacher_id is not None:
                teacher_id = next(
                    (
                        link.source_id
                        for link in page.links
                        if link.kind == "teacher" and link.source_id == user.schedule_teacher_id
                    ),
                    None,
                )
        return ScheduleList(
            items=[
                _entry(row, list(page.links), fetched_at, group_id, teacher_id, None) for row in page.entries
            ],
            meta=PageMeta(limit=1),
            data_as_of=page.completed_at,
        )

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
        """Получить страницу Т2, сохранив ID и привязав курсор к версии снимка."""
        filters = {
            "group_id": group_id,
            "teacher_id": teacher_id,
            "room_id": room_id,
            "student_id": student_id,
        }
        if not any(filters.values()):
            raise ValueError("Нужен основной фильтр расписания")
        for value in filters.values():
            if value is not None and not _is_source_id(value):
                raise ValueError("Для Т2 нужен исходный числовой ID, а не UUID заглушки")
        if date_from > date_to or (date_to - date_from).days >= settings.allowed_period_days:
            raise ValueError("Недопустимый период расписания")
        if isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValueError("Размер страницы должен быть от 1 до 200")
        if include_cancelled:
            raise ApiError(501, "not_implemented", "Т2 не хранит удалённые из источника отменённые занятия")
        parse_schedule_sort(sort)
        selection = hashlib.sha256(
            json.dumps(
                {
                    **filters,
                    "date_from": date_from.isoformat(),
                    "date_to": date_to.isoformat(),
                    "lesson_type": lesson_type,
                    **({"sort": sort} if sort != DEFAULT_SCHEDULE_SORT else {}),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        position = _decode_cursor(cursor, selection) if cursor is not None else None
        if position is not None and not date_from <= position.day <= date_to:
            raise ValueError("Дата курсора вне периода")
        try:
            async with asyncio.timeout(settings.schedule_source_timeout_seconds):
                page = await self._repository.read_page(
                    date_from=date_from,
                    date_to=date_to,
                    **filters,
                    lesson_type=lesson_type,
                    limit=limit,
                    expected_snapshot_id=position.snapshot_id if position else None,
                    expected_snapshot_ids=(
                        (position.snapshot_ids or (position.snapshot_id,)) if position else None
                    ),
                    expected_coverage=position.coverage if position else None,
                    after=(position.day, position.pair_number, position.entry_id) if position else None,
                    sort=sort,
                )
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("schedule_lks_read_failed", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "БД ЛКС недоступна") from exc
        if page is None:
            raise ApiError(
                503, "schedule_snapshot_missing", "В БД ЛКС ещё нет опубликованного снимка для этой выборки"
            )
        links_by_entry: dict[tuple[UUID, str], list[SnapshotEntryLink]] = defaultdict(list)
        for snap_id, link in page.links_by_snapshot_entry:
            links_by_entry[(snap_id, link.entry_id)].append(link)
        links_by_id: dict[str, list[SnapshotEntryLink]] = defaultdict(list)
        for link in page.links:
            links_by_id[link.entry_id].append(link)
        fetched_at = datetime.now(UTC)
        items = [
            _entry(
                row,
                links_by_entry[(row.snapshot_id, row.source_id)]
                if page.links_by_snapshot_entry
                else links_by_id[row.source_id],
                fetched_at,
                group_id,
                teacher_id,
                room_id,
            )
            for row in page.entries
        ]
        next_cursor = None
        if page.next_position is not None:
            snapshot_ids = () if page.coverage else page.snapshot_ids or (page.snapshot_id,)
            next_cursor = (
                base64.urlsafe_b64encode(
                    _Cursor(
                        snapshot_id=page.snapshot_id,
                        snapshot_ids=snapshot_ids,
                        coverage=page.coverage,
                        day=page.next_position[0],
                        pair_number=page.next_position[1],
                        entry_id=page.next_position[2],
                        selection=selection,
                    )
                    .model_dump_json(exclude_defaults=True)
                    .encode()
                )
                .decode()
                .rstrip("=")
            )
        return ScheduleList(
            items=items,
            meta=PageMeta(limit=limit, next_cursor=next_cursor),
            data_as_of=page.completed_at,
        )
