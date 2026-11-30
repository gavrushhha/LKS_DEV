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
