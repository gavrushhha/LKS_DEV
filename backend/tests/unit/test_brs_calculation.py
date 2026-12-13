"""Контрольные примеры обоих скриптов, округление и независимый итог ведомости."""

from math import nextafter
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.brs import (
    AVERAGE_SCRIPT,
    WEIGHTED_SCRIPT,
    GradingRules,
    JournalCoefficients,
    Mark,
    current_rating,
    java_round,
    java_stream_sum,
    session_rating,
)


def rules(script=WEIGHTED_SCRIPT, **coefficients):
    """Составить минимальный типизированный снимок для численных примеров."""
    return GradingRules(
        script_hash=script,
        source_journal_id="1",
        source_journal_guid=uuid4(),
        source_period_id="2",
        source_period_guid=uuid4(),
        source_registry_part_guid=uuid4(),
        source_registry_guid=uuid4(),
        source_orgunit_id="3",
        source_settings_id="4",
        orgunit_path=("3",),
        grade_scale="SCALE_5",
        coefficients=JournalCoefficients(**coefficients),
        events=(),
    )


def test_live_weighted_control_normalized():
    """Повторить обезличенный контроль: source mark1000/100, weight500000/10000, stored50000/10000."""
    result = current_rating(
        rules(answer_weight=0, attendance_weight=0, control_action_weight=50),
        (Mark("1", "m", "action", 10, absent=False, weight=50),),
    )
    assert result.rating == 5.0
    assert result.module_ratings == {"m": 5.0}


def test_weighted_actions_answers_and_attendance_are_not_normalized_average():
    """Применить исходные проценты, отдельную посещаемость и кап текущего рейтинга."""
    marks = (
        Mark("1", "m", "action", 8, weight=30),
        Mark("2", "m", "load", 6, absent=False),
        Mark("3", "m", "load", 10, absent=True),
        Mark("4", "m", "load", None, absent=True, valid_absence=True),
    )
    result = current_rating(rules(answer_weight=10, attendance_weight=30), marks)
    assert result.rating == 4.7  # 2.4 + 0.8 + (1/2)*30*0.1
    assert result.absences == 1 and result.attendance_percent == 50
    assert result.below_admission is None


def test_module_rounding_precedes_final_round_and_cap():
    """Сохранить порядок double-умножений и Math.round, включая пограничную двоичную дробь."""
    result = current_rating(rules(), (Mark("1", "m", "action", 2.01, weight=50),))
    assert result.module_ratings == {"m": 1.0}
    assert result.rating == 1.0
    capped = current_rating(
        rules(), (Mark("1", "m", "action", 10, weight=70), Mark("2", "m", "action", 10, weight=70))
    )
    assert capped.rating == 10 and capped.module_ratings == {"m": 10}


def test_weight_zero_is_not_missing():
    """Не подменять явный ноль весом по умолчанию."""
    result = current_rating(
        rules(answer_weight=0, attendance_weight=0),
        (Mark("1", "m", "action", 10, weight=0), Mark("2", "m", "load", 10, absent=False)),
    )
    assert result.rating == 0 and result.attendance_points == 0


def test_average_variant_and_module_means():
    """Не применять веса взвешенного варианта к скрипту средней оценки."""
    result = current_rating(
        rules(AVERAGE_SCRIPT, answer_weight=100),
        (
            Mark("1", "a", "load", 2, absent=True, valid_absence=True),
            Mark("2", "a", "action", 4, weight=90),
            Mark("3", "b", "load", 5),
        ),
    )
    assert result.rating == pytest.approx(11 / 3)
    assert result.module_ratings == {"a": 3, "b": 5}
    assert result.absences == 1 and result.below_admission is False


@pytest.mark.parametrize(("values", "below"), [([2, 3], True), ([3, 3], False), ([], None)])
def test_average_admission_preserves_unknown_for_empty(values, below):
    """Не использовать границы итоговой оценки вместо допуска и не превращать null в false."""
    result = current_rating(
        rules(AVERAGE_SCRIPT), tuple(Mark(str(i), "m", "load", value) for i, value in enumerate(values))
    )
    assert result.below_admission is below
    assert result.rating is None if not values else result.rating is not None


@pytest.mark.parametrize(
    ("value", "expected"), [(0.5, 1), (1.5, 2), (-0.5, 0), (-1.5, -1), (nextafter(0.5, 0), 0)]
)
def test_java_round_half_goes_toward_positive_infinity(value, expected):
    """Отличить Math.round от банковского round и сложения 0.5 с потерей точности."""
    assert java_round(value) == expected


@pytest.mark.parametrize(
    ("value", "grade"), [(2.99, "2"), (3, "3"), (3.49, "3"), (3.5, "4"), (4.49, "4"), (4.5, "5")]
)
def test_average_session_boundaries(value, grade):
    """Проверить пороги традиционной оценки среднего варианта."""
    assert session_rating(rules(AVERAGE_SCRIPT), value, None).traditional_grade == grade


@pytest.mark.parametrize("kind", ["ppa2", "academic_difference"])
def test_statement_kinds_do_not_use_current_rating(kind):
    """Исключить текущий рейтинг для ППА2 и академической разницы без обновления ведомости."""
    result = session_rating(rules(control_action_weight=30), 9, 10, kind)
    assert result.current_rating is None and result.rating == 3
    assert session_rating(rules(AVERAGE_SCRIPT), 5, None, kind).rating is None


def test_weighted_session_is_separate_and_preserves_groovy_elvis():
    """Сохранить source false ?: true и отдельное округление итогового контроля."""
    result = session_rating(rules(control_action_weight=30, use_brs_in_session=False), 6, 3)
    assert result.rating == 7 and result.current_rating == 6
    assert session_rating(rules(control_action_weight=30), 6, None).state == "missing_final_control"


def test_empty_journal_and_invalid_numeric_inputs():
    """Различить предусмотренный взвешенный ноль, пустую среднюю и непредставимые значения."""
    assert current_rating(rules(), ()).rating == 0
    assert current_rating(rules(AVERAGE_SCRIPT), ()).rating is None
    with pytest.raises(ValueError):
        current_rating(rules(), (Mark("1", "m", "load", 11),))
    with pytest.raises(ValidationError):
        rules(answer_weight=float("nan"))


def test_double_stream_sum_does_not_use_python_fsum():
    """Сохранить компенсационную операцию Java, а не математически более точную другую сумму."""
    assert java_stream_sum([1e16, 1.0, -1e16]) == 0.0
    assert java_stream_sum([1e16, 1.0, 1.0, -1e16]) == 2.0
