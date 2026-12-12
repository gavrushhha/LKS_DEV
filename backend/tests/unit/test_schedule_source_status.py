from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from httpx import AsyncClient

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.main import app
from app.schemas.schedule import SourceStatus

STATUS_URL = "/api/v1/schedule/source-status"


@pytest.fixture(autouse=True)
def trusted_operator(monkeypatch):
    """Сохранить предметные проверки статуса под отдельно проверенной личностью оператора."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("1", "operator", ("operator",))
    )


@pytest.mark.parametrize(
    ("extra_microseconds", "expected_stale"),
    [(0, False), (1, True)],
)
def test_source_status_stale_after_24_hours(extra_microseconds: int, expected_stale: bool) -> None:
    data_as_of = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    now = data_as_of + timedelta(days=1, microseconds=extra_microseconds)
    fields = {
        "data_as_of": data_as_of.isoformat(),
        "last_success_at": now.isoformat(),
    }

    status = SourceStatus.from_stored_fields(fields, now=now)
    payload = status.model_dump(exclude_unset=True)

    assert payload["lag_seconds"] == 86_400
    assert payload["is_stale"] is expected_stale


async def test_source_status_before_first_read(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    store = AsyncMock()
    store.load.return_value = {}
    monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)

    response = await client.get(STATUS_URL)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["mode"] in ("replica", "snapshot")
    assert payload["is_stale"] is True
    assert "last_error" not in payload
    assert "last_attempt_at" not in payload
    assert "last_success_at" not in payload
    assert "lag_seconds" not in payload
    store.load.assert_awaited_once_with()


async def test_source_status_with_bad_date(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tandem_mode", "replica")
    store = AsyncMock()
    store.load.return_value = {
        "last_attempt_at": "2026-11-28T12:00:00+00:00",
        "last_success_at": "invalid",
        "data_as_of": "2026-11-28T12:00:00+00:00",
    }
    monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)
    monkeypatch.setattr(settings, "tandem_schema_version", "test-v1")

    response = await client.get(STATUS_URL)

    assert response.status_code == 200
    payload = response.json()
    assert datetime.fromisoformat(payload["last_attempt_at"]) == datetime(2026, 11, 28, 12, tzinfo=UTC)
    assert payload["is_stale"] is True
    assert payload["source_schema_version"] == "test-v1"
    assert "last_success_at" not in payload
    assert "lag_seconds" not in payload


def test_source_status_openapi_matches_reference() -> None:
    path = Path(__file__).resolve().parents[2] / "openapi" / "openapi.yaml"
    reference = yaml.safe_load(path.read_text(encoding="utf-8"))
    generated = app.openapi()
    expected_operation = reference["paths"][STATUS_URL]["get"]
    operation = generated["paths"][STATUS_URL]["get"]
    for key in ("operationId", "tags", "summary"):
        assert operation[key] == expected_operation[key]
    assert operation["description"].strip() == expected_operation["description"].strip()
    assert operation["responses"] == expected_operation["responses"]
    expected_schema = reference["components"]["schemas"]["SourceStatus"]
    schema = generated["components"]["schemas"]["SourceStatus"]
    assert schema.get("required", []) == expected_schema.get("required", [])
    assert set(schema["properties"]) == set(expected_schema["properties"])
    for name, expected_field in expected_schema["properties"].items():
        field = schema["properties"][name]
        if expected_field.get("nullable"):
            assert {"type": "null"} in field["anyOf"]
            field = next(item for item in field["anyOf"] if item.get("type") != "null")
        for key in ("type", "format", "enum"):
            assert field.get(key) == expected_field.get(key)
