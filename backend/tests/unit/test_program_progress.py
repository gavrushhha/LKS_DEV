"""Проверки завершения дисциплин по обязательным аттестациям."""

import pytest

from app.domain.program_progress import (
    AttestationEvidence,
    ProgramProgressStatus,
    calculate_program_progress,
)


@pytest.mark.parametrize(
    ("passed", "expected"),
    [
        ([], 0.0),
        ([("math", "exam")], 0.0),
        ([("math", "exam"), ("math", "project"), ("math", "exam")], 50.0),
        ([("math", "exam"), ("math", "project"), ("physics", "exam")], 100.0),
    ],
)
def test_program_progress_counts_each_discipline_once(passed, expected):
    """Учесть один раз дисциплину с экзаменом и проектом разных семестров."""
    plan = {"math": ["exam", "project"], "physics": ["exam"]}
    values = [AttestationEvidence(discipline, attestation, True) for discipline, attestation in passed]
    result = calculate_program_progress(plan, values)
    assert result.status == ProgramProgressStatus.AVAILABLE
    assert result.percent == expected


@pytest.mark.parametrize(
    ("plan", "expected"),
    [(None, ProgramProgressStatus.PLAN_UNAVAILABLE), ({}, ProgramProgressStatus.EMPTY_PLAN)],
)
def test_empty_and_unknown_plan_have_distinct_statuses(plan, expected):
    """Вернуть null без деления на ноль и сохранить причину."""
    result = calculate_program_progress(plan, [])
    assert result.percent is None
    assert result.status == expected


def test_progress_does_not_count_ambiguous_or_unconfirmed_attestations():
    """Сохранить знаменатель при спорном результате и неполных связях."""
    plan = {"math": ["exam"], "physics": ["exam"], "design": []}
    evidence = [
        AttestationEvidence("math", "exam", True),
        AttestationEvidence("math", "exam", False),
        AttestationEvidence("physics", "exam", True),
        AttestationEvidence("outside-plan", "exam", True),
    ]
    assert calculate_program_progress(plan, evidence).percent == 33.33
