"""Проверка расчёта плановых и заработанных часов и зачётных единиц."""

from decimal import Decimal
from uuid import uuid4

import pytest

from app.models.curriculum import PlanItem
from app.services.curriculum import plan_workload


@pytest.mark.parametrize(
    (
        "chosen",
        "earned",
        "expected_hours",
        "expected_credits",
        "confirmed_hours",
        "confirmed_credits",
        "complete",
    ),
    [
        (False, None, 40, "2", 40, "2", True),
        (True, None, 70, "3", 40, "2", False),
        (True, False, 70, "3", 40, "2", True),
        (True, True, 70, "3", 70, "3", True),
    ],
)
def test_workload_respects_selection_and_confirmed_outcome(
    chosen: bool,
    earned: bool | None,
    expected_hours: int,
    expected_credits: str,
    confirmed_hours: int,
    confirmed_credits: str,
    complete: bool,
) -> None:
    """Сложить нагрузку без округления и не начислять ЗЕ по неизвестному результату."""
    mandatory = PlanItem(id=uuid4(), hours=40, credits=Decimal("2"), elective_group=None, earned=True)
    elective = PlanItem(id=uuid4(), hours=30, credits=Decimal("1"), elective_group="group", earned=earned)
    workload = plan_workload([mandatory, elective], {elective.id} if chosen else set())
    assert workload.planned_hours == expected_hours
    assert workload.planned_credits == Decimal(expected_credits)
    assert workload.earned_hours == confirmed_hours
    assert workload.earned_credits == Decimal(confirmed_credits)
    assert workload.earned_complete is complete
