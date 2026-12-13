"""Контракт ведомостей, RFC 9457 и независимость скачивания от версии."""

from pathlib import Path

import pytest
import yaml

from app.main import app


def test_statement_contract_copies_match_runtime():
    backend = Path(__file__).resolve().parents[2]
    copies = [
        backend / "openapi/openapi.yaml",
        backend.parent / "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    ]
    assert copies[0].read_bytes() == copies[1].read_bytes()
    reference = yaml.safe_load(copies[0].read_text(encoding="utf-8"))
    actual = app.openapi()
    for path, operations in actual["paths"].items():
        if not path.startswith("/api/v1/statements"):
            continue
        assert reference["paths"][path] == operations
        for operation in operations.values():
            expected_security = (
                "statementFileToken" if path == "/api/v1/statements/files/{file_id}" else "bearerAuth"
            )
            assert operation["security"] == [{expected_security: []}]
            for status, response in operation["responses"].items():
                if int(status) >= 400:
                    assert set(response["content"]) == {"application/problem+json"}
    for name in (
        "StatementResponse",
        "StatementRow",
        "StatementImport",
        "StatementMutation",
        "StatementPage",
    ):
        assert reference["components"]["schemas"][name] == actual["components"]["schemas"][name]


@pytest.mark.parametrize(
    "path", ["/api/v1/statements", "/api/v1/statements/00000000-0000-0000-0000-000000000000"]
)
async def test_statements_require_authentication_before_data(client, path):
    response = await client.get(path)
    assert response.status_code == 401 and response.json()["code"] == "unauthorized"
    assert response.headers["content-type"].startswith("application/problem+json")
