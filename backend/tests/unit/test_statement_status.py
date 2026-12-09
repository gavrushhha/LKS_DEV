"""Проверки статусов ведомости и контракта API."""

from pathlib import Path

import yaml

from app.models.journal import Statement, StatementStatus


def test_statement_statuses_match_openapi() -> None:
    """Сверить допустимые значения модели с контрактом ведомости."""
    path = Path(__file__).resolve().parents[2] / "openapi" / "openapi.yaml"
    contract = yaml.safe_load(path.read_text(encoding="utf-8"))
    statuses = contract["components"]["schemas"]["Statement"]["properties"]["status"]["enum"]
    assert {status.value for status in StatementStatus} == set(statuses)


def test_new_statement_defaults_to_draft() -> None:
    """Проверить начальный статус для новой ведомости при вставке."""
    column = Statement.__table__.c.status
    assert column.default is not None
    assert column.default.arg == StatementStatus.DRAFT.value
