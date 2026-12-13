"""Общее временное ограничение записи отметок и оснований посещаемости."""

from datetime import date, datetime, timedelta

from app.core.config import settings
from app.core.errors import ApiError
from app.domain.rules import within_edit_window


def require_attendance_edit_window(
    lesson_date: date, now: datetime, roles: tuple[str, ...], reason: str | None
) -> None:
    """Проверить включённую границу 30 дней и полномочие с причиной для поздней записи."""
    journal_today = (now + timedelta(minutes=settings.journal_utc_offset_minutes)).date()
    if within_edit_window(lesson_date, journal_today):
        return
    if not set(roles) & {"methodist", "admin"}:
        raise ApiError(
            403,
            "edit_window_expired",
            "Поздняя запись посещаемости доступна только методисту или администратору",
        )
    if not (reason or "").strip():
        raise ApiError(422, "business_rule_violation", "Для поздней записи посещаемости нужна причина")
