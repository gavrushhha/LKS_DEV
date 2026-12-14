"""Снимок исходного рейтинга при подготовке и чтение без повторного расчёта."""

import pytest
from test_statements_postgres import prepare
from test_statements_postgres import statements_api as statements_api

pytestmark = pytest.mark.integration


async def test_first_import_keeps_source_rating_and_reads_do_not_refresh(statements_api):
    """Взять готовый рейтинг Тандема один раз и не менять его обычными просмотрами."""
    ctx = statements_api
    initial = await prepare(ctx)
    assert initial["rows"][0]["current_rating"] == "35.5"
    calls = ctx.source.calls
    changed = ctx.source.snapshot.rows[0].model_copy(update={"current_rating": "12"})
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"rows": [changed]})
    for _ in range(3):
        response = await ctx.client.get(f"/api/v1/statements/{initial['id']}")
        assert response.status_code == 200
        assert response.json()["rows"][0]["current_rating"] == "35.5"
    assert ctx.source.calls == calls
