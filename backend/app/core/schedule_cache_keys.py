"""Общие ключи свежего кэша и резервных копий расписания Т3."""

import hashlib
import json
from datetime import date
from typing import Literal


def build_schedule_entry_cache_key(*, access_scope: str, entry_id: str) -> str:
    """Отделить карточку занятия от страниц, сохранив общую инвалидацию Т3."""
    serialized = json.dumps(["entry", access_scope, entry_id], ensure_ascii=False)
    return f"schedule:v1:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"


def build_schedule_cache_key(
    *,
    access_scope: str,
    date_from: date,
    date_to: date,
    user_id: str | None = None,
    roles: tuple[str, ...] = (),
    group_id: str | None = None,
    teacher_id: str | None = None,
    room_id: str | None = None,
    student_id: str | None = None,
    lesson_type: str | None = None,
    include_cancelled: bool = False,
    view: Literal["flat", "by_day"] = "flat",
    limit: int = 50,
    cursor: str | None = None,
    sort: str = "date,pair_number",
) -> str:
    """Построить стабильный ключ по области видимости и фильтрам; для резервной копии добавить snapshot:."""
    del user_id, roles
    parameters = {
        "access_scope": access_scope,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "group_id": group_id,
        "teacher_id": teacher_id,
        "room_id": room_id,
        "student_id": student_id,
        "lesson_type": lesson_type,
        "include_cancelled": include_cancelled,
        "view": view,
        "limit": limit,
        "cursor": cursor,
    }
    # Сохраняем ключи существующего кэша для сортировки по умолчанию.
    if sort != "date,pair_number":
        parameters["sort"] = sort
    serialized = json.dumps(parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"schedule:v1:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"
