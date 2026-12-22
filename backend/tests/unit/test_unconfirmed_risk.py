"""Отсутствие общей политики риска при сохранении проверенного расчёта рейтинга."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_brs_calculation import rules

from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT, RuleEvent
from app.models.journal import Attendance, Grade, JournalStudent, Lesson
from app.repositories.grading_rules import CheckedRules
from app.repositories.journal_summary import SummaryInputs
from app.services.brs_calculation import TandemSummaryCalculation


@pytest.mark.parametrize("script", [AVERAGE_SCRIPT, WEIGHTED_SCRIPT])
@pytest.mark.parametrize("grade", ["0", "10"])
@pytest.mark.parametrize("status", ["present", "absent"])
async def test_rating_and_attendance_do_not_invent_risk_policy(script, grade, status):
    """Не выдавать bool по старым порогам даже при полном основании и крайних оценках."""
    student, lesson, offering = uuid4(), uuid4(), uuid4()
    config = rules(script).model_copy(
        update={
            "events": (
                RuleEvent(
                    lesson_id=lesson,
                    source_event_id="1",
                    source_event_guid=uuid4(),
                    module_id="m",
                    kind="action",
                    weight=50,
                ),
            )
        }
    )
    now = datetime.now(UTC)
    inputs = SummaryInputs(
        offering,
        None,
        (JournalStudent(id=student, group_id="g", name="Тест"),),
        (Grade(student_id=student, lesson_id=lesson, grade_type="control", value=grade),),
        (Attendance(student_id=student, lesson_id=lesson, status=status, absence_valid=False),),
        (Lesson(id=lesson, offering_id=offering, date=date(2026, 1, 1)),),
        False,
        CheckedRules(config, "test", now),
        (
            SimpleNamespace(
                student_id=student,
                source_student_guid=student,
                source_journal_guid=config.source_journal_guid,
                source_group_id="g",
            ),
        ),
        (
            SimpleNamespace(
                student_id=student,
                lesson_id=lesson,
                is_class=True,
                required=True,
                cancelled=False,
                completed=True,
                completed_at=now,
                revision="test",
                provenance="synthetic",
            ),
        ),
    )
    (result,) = await TandemSummaryCalculation().calculate(inputs)
    assert result.grades_count == 1 and result.brs_points is not None
    assert result.risk is None and result.risk_status == "unknown"
    assert result.risk_reasons == ["risk_policy_unconfirmed"]
    assert result.risk_below_admission is None and result.risk_absence_excess is None
    assert result.risk_basis.confirmed_denominator == 1
