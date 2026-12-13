"""Обезличенная численная сверка прочитанных исходных значений общим ядром."""

import pytest
from test_brs_calculation import rules

from app.domain.brs import Mark, current_rating, session_rating


@pytest.mark.parametrize(
    "action,load,cache",
    [
        (800, 1000, 37000),
        (500, 500, 25000),
        (700, 700, 31000),
        (800, 900, 36000),
        (900, 1000, 39000),
        (900, 700, 34000),
        (1000, 1000, 40000),
        (500, 800, 30000),
        (1000, 1000, 40000),
        (None, None, 0),
    ],
)
def test_anonymized_source_marks_match_current_cache(action, load, cache):
    """Сверить текущие 22 колонки; дата кэша не объявляется историческим oracle."""
    checked = rules(answer_weight=15, attendance_weight=10, control_action_weight=60)
    marks = [
        Mark(
            "1",
            "m",
            "action",
            action / 100 if action is not None else None,
            absent=False if action is not None else None,
            weight=15,
        )
    ]
    marks += [
        Mark(
            str(index + 2),
            "m",
            "load",
            load / 100 if index == 0 and load is not None else None,
            absent=False if index == 0 and load is not None else None,
        )
        for index in range(21)
    ]
    assert current_rating(checked, tuple(marks)).rating == cache / 10000


@pytest.mark.parametrize(
    "fixed,scored,total",
    [
        (370, 1000, 10),
        (250, 600, 6),
        (100, 0, 1),
        (360, 600, 7),
        (390, 800, 9),
        (340, 800, 8),
        (400, 800, 9),
        (300, 600, 7),
        (400, 800, 9),
    ],
)
def test_anonymized_session_points_are_control_input_not_ready_total(fixed, scored, total):
    """Сверить девять итогов ядра и грубую традиционную шкалу без ложного stored-total oracle."""
    checked = rules(answer_weight=15, attendance_weight=10, control_action_weight=60).model_copy(
        update={"grade_scale": "SCALE_2"}
    )
    result = session_rating(checked, fixed / 100, scored / 100)
    assert result.rating == total
    assert result.traditional_grade == ("Зачтено" if total >= 5 else "Не зачтено")
