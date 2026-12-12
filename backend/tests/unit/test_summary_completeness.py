"""Обязательные provenance и статусы частичного результата сводки."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.schemas.summary import StudentSummary


def partial_payload():
    """Подготовить явный partial с известной attendance и пустой средней."""
    return {
        "student": {"id": "1", "name": "Студент"},
        "avg": None,
        "brs_points": None,
        "grades_count": 0,
        "absences": 0,
        "lates": 0,
        "risk": None,
        "risk_status": "unknown",
        "risk_reasons": ["empty_average"],
        "calculation_status": "partial",
        "source_allowed": None,
        "script_hash": "6efba394dae624a91f4c61c02400f5d0",
        "rule_revision": "a" * 64,
        "rule_imported_at": datetime.now(UTC),
        "risk_policy_version": "lks-risk-20261212-v1",
        "risk_below_admission": None,
        "risk_absence_excess": False,
        "risk_basis": {
            "numerator": 0,
            "confirmed_denominator": 1,
            "unknown_lessons": 0,
            "unmarked_lessons": 0,
            "revisions": ["confirmed"],
            "provenance": ["local_confirmation"],
        },
    }


@pytest.mark.parametrize(
    "field",
    [
        "calculation_status",
        "source_allowed",
        "script_hash",
        "rule_revision",
        "rule_imported_at",
        "risk_policy_version",
        "risk_below_admission",
        "risk_absence_excess",
        "risk_basis",
    ],
)
def test_missing_completeness_field_is_rejected(field):
    """Не принимать молчаливые calculated/None вместо обязательных сведений."""
    payload = partial_payload()
    del payload[field]
    with pytest.raises(ValidationError):
        StudentSummary.model_validate(payload)


def test_explicit_partial_preserves_unknown_branches():
    """Разрешить null как явную неизвестность ветки при полном provenance."""
    result = StudentSummary.model_validate(partial_payload())
    assert result.risk is None and result.calculation_status == "partial"
    assert result.risk_below_admission is None and result.risk_absence_excess is False
