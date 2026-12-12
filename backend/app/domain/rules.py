"""Сроки, состояние и условия изменения записей журнала."""

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from uuid import UUID

EDIT_WINDOW_DAYS = 30
COMMENT_REQUIRED_AFTER_HOURS = 24
MIN_COMMENT_LENGTH = 10


def is_grade_in_scale(value: str, values: list[str]) -> bool:
    """Проверить значение оценки по предоставленному списку значений шкалы."""
    return value in values


def within_edit_window(lesson_date: date, today: date) -> bool:
    """Правка разрешена в течение 30 дней после даты занятия."""
    return (today - lesson_date) <= timedelta(days=EDIT_WINDOW_DAYS)


def within_grade_edit_window(created_at: datetime, now: datetime, lesson_date: date | None) -> bool:
    """Отсчитать срок от занятия либо точного времени создания оценки без занятия."""
    if lesson_date is not None:
        return within_edit_window(lesson_date, now.date())
    return now - created_at <= timedelta(days=EDIT_WINDOW_DAYS)


def statement_is_locked(status: str | None) -> bool:
    """Разрешить изменение только до появления ведомости или в явном локальном черновике."""
    return status is not None and status != "draft"


def comment_required(
    grade_created_at: datetime, now: datetime, new_value: str, old_value: str | None
) -> bool:
    """Комментарий обязателен: позже 24 ч или при понижении оценки."""
    if old_value is not None and new_value < old_value:
        return True
    return (now - grade_created_at).total_seconds() > COMMENT_REQUIRED_AFTER_HOURS * 3600


def is_grade_lower(old_value: str, new_value: str, values: list[str], pass_value: str | None) -> bool:
    """Определить понижение числовой или двухзначной зачётной шкалы."""
    if old_value not in values or new_value not in values:
        raise ValueError("Оценка не входит в шкалу")
    if old_value == new_value:
        return False
    try:
        old_number, new_number = Decimal(old_value), Decimal(new_value)
        if old_number.is_finite() and new_number.is_finite():
            return new_number < old_number
    except InvalidOperation:
        pass
    if len(values) == 2 and pass_value in values:
        return old_value == pass_value and new_value != pass_value
    raise ValueError("Порядок значений шкалы не определён")


def grade_etag(grade_id: UUID, updated_at: datetime) -> str:
    """Вычислить ETag оценки из идентификатора и версии изменения."""
    return '"' + sha256(f"{grade_id}:{updated_at.isoformat()}".encode()).hexdigest() + '"'
