from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from app.main import app
from app.schemas.schedule import SourceStatus


@pytest.mark.parametrize(
    ("extra_microseconds", "expected_stale"),
    [(0, False), (1, True)],
)
def test_source_status_stale_after_24_hours(
    extra_microseconds: int, expected_stale: bool
) -> None:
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


async def test_source_status_before_first_read(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AsyncMock()
    store.load.return_value = {}
    monkeypatch.setattr(app.state, "schedule_source_status", store, raising=False)

    response = await client.get("/api/v1/schedule/source-status")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["mode"] in ("replica", "snapshot")
    assert payload["is_stale"] is True
    assert payload["last_error"] is None
    assert "last_attempt_at" not in payload
    assert "last_success_at" not in payload
    assert "lag_seconds" not in payload
    store.load.assert_awaited_once_with()
