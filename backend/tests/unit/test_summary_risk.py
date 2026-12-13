"""Проверка подтверждённого правила риска сводки."""

from decimal import Decimal

import pytest

from app.domain.summary import calculate_risk


@pytest.mark.parametrize(
    ("absence", "points", "threshold", "expected"),
    [
        ("0.25", "60", "60", False),
        ("0.2501", "60", "60", True),
        ("0", "59.99", "60", True),
        ("1", "0", "60", True),
        ("0", "80", "60", False),
    ],
)
def test_risk_boundaries(absence: str, points: str, threshold: str, expected: bool) -> None:
    """Проверить строгие границы доли пропусков и порога допуска."""
    assert calculate_risk(Decimal(absence), Decimal(points), Decimal(threshold)) is expected


@pytest.mark.parametrize(
    ("absence", "points", "threshold"),
    [("-0.01", "60", "60"), ("1.01", "60", "60"), ("NaN", "60", "60"), ("0", "Infinity", "60")],
)
def test_risk_rejects_invalid_data(absence: str, points: str, threshold: str) -> None:
    """Не вычислять риск по недостоверным числовым данным."""
    with pytest.raises(ValueError):
        calculate_risk(Decimal(absence), Decimal(points), Decimal(threshold))
