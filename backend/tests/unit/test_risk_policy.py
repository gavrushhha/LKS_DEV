"""Локальная политика риска: подтверждённые занятия, неизвестность и точная граница."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_brs_calculation import rules

from app.domain.brs import AVERAGE_SCRIPT, Mark, RuleEvent, current_rating
from app.domain.risk import absence_risk


def make_case(count=4):
    """Создать отдельные локальные занятия и один связанный source event."""
    identifiers = [uuid4() for _ in range(count)]
    now = datetime.now(UTC)
    config = rules().model_copy(
        update={
            "events": (
                RuleEvent(
                    lesson_id=identifiers[0],
                    source_event_id="1",
                    source_event_guid=uuid4(),
                    module_id="m",
                    kind="load",
                ),
            )
        }
    )
    basis = {
        key: SimpleNamespace(
            is_class=True,
            required=True,
            cancelled=False,
            completed=True,
            completed_at=now - timedelta(seconds=1),
            revision="revision",
            provenance="local_confirmation",
        )
        for key in identifiers
    }
    marks = {key: SimpleNamespace(status="present", absence_valid=False) for key in identifiers}
    return config, identifiers, basis, marks, now


@pytest.mark.parametrize(
    "count,absences,expected", [(4, 1, False), (3, 1, True), (4, 0, False), (4, 2, True)]
)
def test_absence_threshold_is_strict_without_rounding(count, absences, expected):
    """Сравнить 4*N>D, не превращая ровно 25 процентов в превышение."""
    config, ids, basis, marks, now = make_case(count)
    for key in ids[:absences]:
        marks[key].status = "absent"
    result = absence_risk(config, basis, marks, frozenset(ids), frozenset(), now)
    assert result.value is expected and result.denominator == count


@pytest.mark.parametrize(
    "extra_mark,expected", [(None, None), ("present", False), ("late", False), ("absent", True)]
)
def test_unmapped_extra_lesson_is_in_business_risk(extra_mark, expected):
    """Не потерять подтверждённое локальное extra занятие вне rules.events."""
    config, ids, basis, marks, now = make_case(2)
    if extra_mark is None:
        del marks[ids[1]]
    else:
        marks[ids[1]].status = extra_mark
    result = absence_risk(config, basis, marks, frozenset(ids), frozenset(), now)
    assert result.value is expected and result.denominator == 2
    assert result.unmarked_lessons == int(extra_mark is None)


def test_unmapped_extra_without_basis_is_unknown_and_future_is_excluded():
    """Отсутствие основания не равно отсутствию занятия; будущее исключается явно."""
    config, ids, basis, marks, now = make_case(2)
    del basis[ids[1]]
    assert absence_risk(config, basis, marks, frozenset(ids), frozenset(), now).value is None
    result = absence_risk(config, basis, marks, frozenset(ids), frozenset({ids[1]}), now)
    assert result.value is False and result.denominator == 1


@pytest.mark.parametrize(
    "field,value", [("required", False), ("cancelled", True), ("is_class", False), ("completed", False)]
)
def test_explicit_exclusions_do_not_need_invented_marks(field, value):
    """Не считать необязательное, отменённое или незавершённое занятие пропуском."""
    config, ids, basis, marks, now = make_case(2)
    setattr(basis[ids[1]], field, value)
    del marks[ids[1]]
    result = absence_risk(config, basis, marks, frozenset(ids), frozenset(), now)
    assert result.value is False and result.denominator == 1


def test_valid_absence_is_excluded_and_missing_mark_is_not_absence():
    """Различить уважительное отсутствие, неустановленную отметку и D=0."""
    config, ids, basis, marks, now = make_case(1)
    marks[ids[0]].status, marks[ids[0]].absence_valid = "absent", True
    result = absence_risk(config, basis, marks, frozenset(ids), frozenset(), now)
    assert result.value is None and result.denominator == 0 and result.numerator == 0
    del marks[ids[0]]
    result = absence_risk(config, basis, marks, frozenset(ids), frozenset(), now)
    assert result.value is None and result.unmarked_lessons == 1 and result.numerator == 0


def test_proven_true_survives_favourable_unknown_marks():
    """Сохранить доказанный риск, даже если неизвестная отметка окажется присутствием."""
    config, ids, basis, marks, now = make_case(3)
    marks[ids[0]].status = "absent"
    del marks[ids[1]]
    assert absence_risk(config, basis, marks, frozenset(ids), frozenset(), now).value is True


def test_empty_module_does_not_null_total_average_or_admission():
    """Пустой модуль не скрывает среднюю 2 другого модуля и доказанный балльный риск."""
    config = rules(AVERAGE_SCRIPT).model_copy(
        update={
            "events": (
                RuleEvent(source_event_id="1", source_event_guid=uuid4(), module_id="empty", kind="load"),
            )
        }
    )
    result = current_rating(config, (Mark("2", "other", "load", 2),))
    assert result.module_ratings == {"empty": None, "other": 2}
    assert result.average == 2 and result.source_allowed is False and result.below_admission is True
    empty = current_rating(config, ())
    assert empty.average is None and empty.source_allowed is None
