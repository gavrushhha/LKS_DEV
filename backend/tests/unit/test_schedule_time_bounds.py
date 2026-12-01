"""Границы времени подтверждённого снимка Т4.1."""

import pytest

from app.core.errors import ApiError
from app.services.lks_schedule_source import _time


@pytest.mark.parametrize("value", [-1, 1440, 1500])
def test_invalid_time(value):
    """Отклонить время вне суток вместо некорректной строки HH:MM."""
    with pytest.raises(ApiError):
        _time(value)


@pytest.mark.parametrize("value,expected", [(None, None), (0, "00:00"), (1439, "23:59")])
def test_valid_time(value, expected):
    """Сохранить пустое значение и корректные границы суток."""
    assert _time(value) == expected


def test_old_cached_entry_with_invalid_interval_fails_validation():
    """Отклонить ранее сохранённое занятие с отрицательной длительностью."""
    from pydantic import ValidationError

    from app.schemas.schedule import ScheduleList

    with pytest.raises(ValidationError, match="Окончание"):
        ScheduleList.model_validate_json(
            '{"items":[{"id":"1","date":"2026-11-30","pair_number":1,"starts_at":"09:00","ends_at":"08:20"}]}'
        )
