"""Преобразование локальных снимков Т2 в формат API расписания."""

import asyncio
import base64
import hashlib
import json
from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, StrictStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.schedule_snapshot import SnapshotScheduleEntry
from app.repositories.schedule_repository import ScheduleRepository
from app.schemas.common import PageMeta, Ref
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceInfo
from app.services.snapshot_read import SnapshotEntryLink

logger = get_logger(__name__)


class _Cursor(BaseModel):
    """Версия снимка, позиция и параметры выборки одной страницы."""

    snapshot_id: UUID
    day: date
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


def _time(minutes: int | None) -> str | None:
    """Преобразовать подтверждённые минуты от полуночи во время занятия."""
    return None if minutes is None else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _reference(links: list[SnapshotEntryLink], kind: str, selected_id: str | None = None) -> Ref | None:
    """Вернуть однозначную ссылку, не выбирая случайный объект из нескольких."""
    matches = [link for link in links if link.kind == kind]
    if selected_id is not None:
        matches = [link for link in matches if link.source_id == selected_id]
    if not matches:
        return None
    if len(matches) > 1:
        raise ApiError(
            503,
            "schedule_projection_ambiguous",
            "Формат API не позволяет однозначно показать связи занятия",
            detail=f"Нужна поддержка нескольких ссылок: {kind}",
        )
    link = matches[0]
    return Ref(id=link.source_id, name=link.name or f"ID {link.source_id}")


def _entry(
    row: SnapshotScheduleEntry,
    links: list[SnapshotEntryLink],
    fetched_at: datetime,
    group_id: str | None,
    teacher_id: str | None,
    room_id: str | None,
) -> ScheduleEntry:
    """Собрать ответ только из подтверждённых полей Т2."""
    parity: Literal["odd", "even", "every"]
    if row.week_parity == "odd":
        parity = "odd"
    elif row.week_parity == "even":
        parity = "even"
    elif row.week_parity == "every":
        parity = "every"
    else:
        raise ApiError(503, "schedule_data_incomplete", "В Т2 не определено чередование недель занятия")
    if row.pair_number is None:
        raise ApiError(503, "schedule_data_incomplete", "В Т2 не определён номер пары")
    return ScheduleEntry(
        id=row.source_id,
        date=row.lesson_date,
        pair_number=row.pair_number,
        starts_at=_time(row.start_minutes),
        ends_at=_time(row.end_minutes),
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
            if value is not None and (
                not value.isascii()
                or not value.isdecimal()
                or not 0 < int(value) < 2**63
                or str(int(value)) != value
            ):
                raise ValueError("Для Т2 нужен исходный числовой ID, а не UUID заглушки")
        if date_from > date_to or (date_to - date_from).days >= settings.allowed_period_days:
            raise ValueError("Недопустимый период расписания")
        if isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValueError("Размер страницы должен быть от 1 до 200")
        if include_cancelled:
            raise ApiError(501, "not_implemented", "Т2 не хранит удалённые из источника отменённые занятия")
        selection = hashlib.sha256(
            json.dumps(
                {
                    **filters,
                    "date_from": date_from.isoformat(),
                    "date_to": date_to.isoformat(),
                    "lesson_type": lesson_type,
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
                    after=(position.day, position.entry_id) if position else None,
                )
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("schedule_lks_read_failed", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "БД ЛКС недоступна") from exc
        if page is None:
            raise ApiError(
                503, "schedule_snapshot_missing", "В БД ЛКС ещё нет опубликованного снимка для этой выборки"
            )
        links_by_entry: dict[str, list[SnapshotEntryLink]] = defaultdict(list)
        for link in page.links:
            links_by_entry[link.entry_id].append(link)
        fetched_at = datetime.now(UTC)
        items = [
            _entry(row, links_by_entry[row.source_id], fetched_at, group_id, teacher_id, room_id)
            for row in page.entries
        ]
        next_cursor = None
        if page.next_position is not None:
            next_cursor = (
                base64.urlsafe_b64encode(
                    _Cursor(
                        snapshot_id=page.snapshot_id,
                        day=page.next_position[0],
                        entry_id=page.next_position[1],
                        selection=selection,
                    )
                    .model_dump_json()
                    .encode()
                )
                .decode()
                .rstrip("=")
            )
        return ScheduleList(items=items, meta=PageMeta(limit=limit, next_cursor=next_cursor))
