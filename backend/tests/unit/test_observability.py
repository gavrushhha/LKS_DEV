"""Проверки диагностических событий HTTP и очереди."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import create_engine, text

from app import main
from app.core.errors import ApiError
from scripts import tandem_worker


async def test_http_request_records_template_status(client: AsyncClient, monkeypatch) -> None:
    logger = MagicMock()
    contexts = []
    logger.info.side_effect = lambda *args, **kwargs: contexts.append(structlog.contextvars.get_contextvars())
    monkeypatch.setattr(main, "logger", logger)
    response = await client.get(
        "/api/v1/statements/synthetic-identifier?private=synthetic-secret",
        headers={"X-Request-ID": "synthetic-trace"},
    )
    assert response.status_code == 501
    (name,) = logger.info.call_args.args
    fields = logger.info.call_args.kwargs
    assert name == "observability_http_request"
    assert fields["route"] == "/api/v1/statements/{statement_id}"
    assert fields["status_code"] == 501
    assert fields["duration_seconds"] >= 0
    assert contexts == [{"trace_id": "synthetic-trace"}]
    assert "synthetic-identifier" not in str(fields)
    assert "synthetic-secret" not in str(fields)


@pytest.mark.parametrize("status", [200, 400, 500])
async def test_http_request_records_response_status(client: AsyncClient, monkeypatch, status: int) -> None:
    logger = MagicMock()
    monkeypatch.setattr(main, "logger", logger)

    async def fail() -> None:
        if status == 200:
            return
        if status == 400:
            raise ApiError(400, "bad_request", "Неверный запрос")
        raise RuntimeError("synthetic secret")

    main.app.add_api_route("/api/v1/statements/_observability_test", fail, methods=["PUT"])
    try:
        response = await client.put("/api/v1/statements/_observability_test")
        assert response.status_code == status
        fields = logger.info.call_args.kwargs
        assert fields["status_code"] == status
        assert fields["route"] == "/api/v1/statements/_observability_test"
        assert "synthetic secret" not in str(fields)
    finally:
        main.app.router.routes.pop()


@pytest.mark.parametrize("count,age", [(0, None), (2, 60)])
async def test_queue_snapshot_logs_count_and_oldest_age(monkeypatch, count, age) -> None:
    logger = MagicMock()
    monkeypatch.setattr(tandem_worker, "logger", logger)
    result = MagicMock()
    result.one.return_value = (count, None if age is None else datetime.now(UTC) - timedelta(seconds=age))
    session = AsyncMock()
    session.execute.return_value = result
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    await tandem_worker._log_queue_metrics(lambda: context)
    fields = logger.info.call_args.kwargs
    assert fields["pending_count"] == count
    if age is None:
        assert fields["oldest_pending_seconds"] == 0
    else:
        assert 60 <= fields["oldest_pending_seconds"] < 65


async def test_queue_snapshot_counts_only_undelivered_rows(monkeypatch) -> None:
    logger = MagicMock()
    monkeypatch.setattr(tandem_worker, "logger", logger)
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("ATTACH DATABASE ':memory:' AS education"))
            conn.execute(
                text("CREATE TABLE education.tandem_outbox (created_at DATETIME, delivered_at DATETIME)")
            )
            now = datetime.now(UTC).replace(tzinfo=None)
            conn.execute(
                text("INSERT INTO education.tandem_outbox VALUES (:created, NULL), (:created, :delivered)"),
                {"created": now - timedelta(seconds=120), "delivered": now},
            )
            session = AsyncMock()
            session.execute.side_effect = lambda statement: conn.execute(statement)
            context = MagicMock()
            context.__aenter__ = AsyncMock(return_value=session)
            context.__aexit__ = AsyncMock(return_value=None)
            await tandem_worker._log_queue_metrics(lambda: context)
        fields = logger.info.call_args.kwargs
        assert fields["pending_count"] == 1
        assert 120 <= fields["oldest_pending_seconds"] < 135
    finally:
        engine.dispose()
