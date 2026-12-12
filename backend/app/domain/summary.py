"""Подтверждённые предметные правила сводки журнала."""

from decimal import Decimal


def calculate_risk(absence_fraction: Decimal, points: Decimal, admission_threshold: Decimal) -> bool:
    """Определить риск по доле пропусков и согласованному порогу допуска."""
    if not all(value.is_finite() for value in (absence_fraction, points, admission_threshold)):
        raise ValueError("Для расчёта риска требуются конечные числовые значения")
    if not Decimal(0) <= absence_fraction <= Decimal(1):
        raise ValueError("Доля пропусков должна находиться в диапазоне от 0 до 1")
    return absence_fraction > Decimal("0.25") or points < admission_threshold
