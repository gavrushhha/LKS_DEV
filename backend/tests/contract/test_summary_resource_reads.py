"""Проверки предлагаемого GET шкал и границы защищённой сводки."""

from copy import deepcopy

import pytest

from app.main import app
from scripts.export_openapi import verify_openapi_contract


def test_scoped_read_contracts_match_both_references():
    """Сверить авторизацию, фильтры, ответы и проекцию с обеими спецификациями."""
    verify_openapi_contract(app.openapi())


@pytest.mark.parametrize(
    "route", ["/api/v1/grading-scales", "/api/v1/journal/offerings/{offering_id}/summary"]
)
@pytest.mark.parametrize("field", ["security", "parameters", "responses"])
def test_contract_rejects_unprotected_or_widened_read(route, field):
    """Обнаружить исчезновение авторизации, фильтров либо согласованных ошибок."""
    schema = deepcopy(app.openapi())
    schema["paths"][route]["get"][field] = [] if field != "responses" else {}
    with pytest.raises(ValueError):
        verify_openapi_contract(schema)
