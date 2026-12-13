"""Проверки предлагаемого GET шкал и границы защищённой сводки."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.main import app
from app.schemas.common import Ref
from app.schemas.summary import StudentSummary
from scripts.export_openapi import GRADEBOOK_ROUTES, verify_openapi_contract


def test_scoped_read_contracts_match_both_references():
    """Сверить авторизацию, фильтры, ответы и проекцию с обеими спецификациями."""
    verify_openapi_contract(app.openapi())


@pytest.mark.parametrize(
    "route", ["/api/v1/grading-scales", "/api/v1/journal/offerings/{offering_id}/summary", *GRADEBOOK_ROUTES]
)
@pytest.mark.parametrize("field", ["security", "parameters", "responses"])
def test_contract_rejects_unprotected_or_widened_read(route, field):
    """Обнаружить исчезновение авторизации, фильтров либо согласованных ошибок."""
    schema = deepcopy(app.openapi())
    schema["paths"][route]["get"][field] = [] if field != "responses" else {}
    with pytest.raises(ValueError):
        verify_openapi_contract(schema)


def test_contract_rejects_gradebook_response_field_changes():
    """Обнаружить изменение состава полей аттестации."""
    schema = deepcopy(app.openapi())
    schema["components"]["schemas"]["GradebookAssessment"]["properties"].pop("publication_state")
    with pytest.raises(ValueError, match="GradebookAssessment"):
        verify_openapi_contract(schema)


@pytest.mark.parametrize("risk", [None, False])
def test_risk_cannot_silently_change_known_state(risk):
    """Запретить молчаливый null и ложное unknown у достоверного boolean результата."""
    with pytest.raises(ValidationError, match="риска|риск"):
        StudentSummary(
            student=Ref(id="1", name="Студент"),
            avg=None,
            brs_points=None,
            grades_count=0,
            absences=0,
            lates=0,
            risk=risk,
            risk_reasons=[],
            calculation_status="partial" if risk is None else "calculated",
            source_allowed=None,
            script_hash="synthetic",
            rule_revision="synthetic",
            rule_imported_at=datetime.now(UTC),
            risk_policy_version="synthetic",
            risk_below_admission=None,
            risk_absence_excess=False,
            risk_basis={
                "numerator": 0,
                "confirmed_denominator": 1,
                "unknown_lessons": 0,
                "unmarked_lessons": 0,
                "revisions": ["synthetic"],
                "provenance": ["synthetic"],
            },
            risk_status="known" if risk is None else "unknown",
        )
