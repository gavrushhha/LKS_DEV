"""Общие ключи свежего кэша и резервных копий расписания Т3."""

import hashlib
import json
from datetime import date
from typing import Literal


def build_schedule_cache_key(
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
) -> str:
    """Построить стабильный ключ; для резервной копии добавить к нему snapshot:."""
    parameters = {
        "user_id": user_id,
        "roles": sorted(set(roles)),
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
    serialized = json.dumps(parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"schedule:v1:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"
