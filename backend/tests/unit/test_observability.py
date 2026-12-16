"""Проверки диагностических событий HTTP и очереди."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import create_engine, text

from app import main
from app.core import outbox_monitor
from app.core.deps import get_current_user
from app.core.errors import ApiError
from app.core.http_metrics import registry


@pytest.mark.parametrize(
    ("resource", "operation"),
    [("grades:bulk", "grades_bulk"), ("attendance:bulk", "attendance_bulk")],
)
async def test_bulk_route_server_error_increments_red_counter(
    client, monkeypatch, resource, operation
) -> None:
    """Учесть 500 на настоящем маршруте журнала без идентификатора в метках."""

    async def fail() -> None:
        raise RuntimeError("synthetic failure")

    labels = {"operation": operation, "method": "POST", "status_class": "5xx"}
    before = registry.get_sample_value("lks_http_requests_total", labels) or 0
    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, fail)
    response = await client.post(
        f"/api/v1/journal/offerings/00000000-0000-4000-8000-000000000001/{resource}",
        json={},
    )
    assert response.status_code == 500
    assert registry.get_sample_value("lks_http_requests_total", labels) == before + 1


async def test_http_request_records_template_status(client: AsyncClient, monkeypatch) -> None:
    logger = MagicMock()
    contexts = []
    logger.info.side_effect = lambda *args, **kwargs: contexts.append(structlog.contextvars.get_contextvars())
    monkeypatch.setattr(main, "logger", logger)
    response = await client.get(
        "/api/v1/statements/synthetic-identifier?private=synthetic-secret",
        headers={"X-Request-ID": "synthetic-trace"},
    )
    assert response.status_code in {400, 401, 403, 503}
    (name,) = logger.info.call_args.args
    fields = logger.info.call_args.kwargs
    assert name == "observability_http_request"
    assert fields["route"] == "/api/v1/statements/{statement_id}"
    assert fields["status_code"] == response.status_code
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


async def test_event_queues_count_pending_separately(monkeypatch) -> None:
    """Считать только ожидающие строки всех трёх очередей."""
    logger = MagicMock()
    monkeypatch.setattr(outbox_monitor, "logger", logger)
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("ATTACH DATABASE ':memory:' AS education"))
            conn.execute(
                text("CREATE TABLE education.outbox_event (occurred_at DATETIME, published_at DATETIME)")
            )
            conn.execute(
                text("CREATE TABLE education.statement_event (created_at DATETIME, delivered_at DATETIME)")
            )
            conn.execute(
                text("CREATE TABLE education.tandem_outbox (created_at DATETIME, delivered_at DATETIME)")
            )
            now = datetime.now(UTC).replace(tzinfo=None)
            conn.execute(
                text("INSERT INTO education.tandem_outbox VALUES (:created, NULL), (:created, :done)"),
                {"created": now - timedelta(seconds=60), "done": now},
            )
            conn.execute(
                text("INSERT INTO education.outbox_event VALUES (:created, NULL), (:created, :done)"),
                {"created": now - timedelta(seconds=120), "done": now},
            )
            session = AsyncMock()
            session.execute.side_effect = lambda statement: conn.execute(statement)
            context = MagicMock()
            context.__aenter__ = AsyncMock(return_value=session)
            context.__aexit__ = AsyncMock(return_value=None)
            await outbox_monitor.sample_outboxes(lambda: context)
        events, statements, tandem = [call.kwargs for call in logger.info.call_args_list]
        assert tandem["queue"] == "tandem" and tandem["pending_count"] == 1
        assert 60 <= tandem["oldest_pending_seconds"] < 75
        assert events["queue"] == "events" and events["pending_count"] == 1
        assert 120 <= events["oldest_pending_seconds"] < 135
        assert statements == {"queue": "statements", "pending_count": 0, "oldest_pending_seconds": 0.0}
    finally:
        engine.dispose()


async def test_event_queue_failure_does_not_hide_other_queue(monkeypatch) -> None:
    logger = MagicMock()
    monkeypatch.setattr(outbox_monitor, "logger", logger)
    result = MagicMock()
    result.one.return_value = (0, None)
    session = AsyncMock()
    session.execute.side_effect = [ConnectionError("synthetic secret"), result, result]
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    await outbox_monitor.sample_outboxes(lambda: context)
    assert logger.warning.call_args.kwargs == {"queue": "events", "error_type": "ConnectionError"}
    assert [call.kwargs["queue"] for call in logger.info.call_args_list] == ["statements", "tandem"]
    assert "synthetic secret" not in str(logger.mock_calls)


async def test_source_age_unknown_and_known_are_distinct(monkeypatch) -> None:
    """Не выдавать отсутствие данных источника за нулевую задержку."""
    monkeypatch.setattr(outbox_monitor.settings, "tandem_mode", "replica")
    store = AsyncMock()
    store.load.return_value = None
    await outbox_monitor.sample_source_status(store, MagicMock())
    assert outbox_monitor.source_known._value.get() == 0
    now = datetime.now(UTC)
    store.load.return_value = {
        "last_success_at": now.isoformat(),
        "data_as_of": (now - timedelta(seconds=120)).isoformat(),
    }
    await outbox_monitor.sample_source_status(store, MagicMock())
    assert outbox_monitor.source_known._value.get() == 1
    assert 115 <= now.timestamp() - outbox_monitor.source_timestamp._value.get() <= 125


@pytest.mark.parametrize("blocked", ["enter", "execute"])
async def test_queue_timeout_preserves_last_success_and_recovers(monkeypatch, blocked) -> None:
    """Ограничить ожидание пула и SQL, сохранить остальные очереди и восстановить снимок."""
    monkeypatch.setattr(outbox_monitor, "_POLL_TIMEOUT_SECONDS", 0.05)
    result = MagicMock()
    result.one.return_value = (3, None)

    def sessions():
        session = AsyncMock()
        session.__aenter__.return_value = session
        session.execute.return_value = result
        return session

    labels = {"queue": "events"}
    async with asyncio.timeout(2):
        await outbox_monitor.sample_outboxes(sessions)
        last = registry.get_sample_value("lks_outbox_last_success_timestamp_seconds", labels)
        assert last and registry.get_sample_value("lks_outbox_sample_ok", labels) == 1
        stalled = sessions()
        operation = stalled.__aenter__ if blocked == "enter" else stalled.execute
        operation.side_effect = _stall
        cycle = iter([stalled, sessions(), sessions()])
        await outbox_monitor.sample_outboxes(lambda: next(cycle))
        assert registry.get_sample_value("lks_outbox_sample_ok", labels) == 0
        assert registry.get_sample_value("lks_outbox_last_success_timestamp_seconds", labels) == last
        for queue in ("statements", "tandem"):
            assert registry.get_sample_value("lks_outbox_sample_ok", {"queue": queue}) == 1
            assert (
                registry.get_sample_value("lks_outbox_last_success_timestamp_seconds", {"queue": queue})
                > last
            )
        await outbox_monitor.sample_outboxes(sessions)
        assert registry.get_sample_value("lks_outbox_sample_ok", labels) == 1
        assert registry.get_sample_value("lks_outbox_last_success_timestamp_seconds", labels) > last


async def _stall(*args):
    await asyncio.Event().wait()


async def test_cancel_monitor_closes_sessions_and_invalidates_snapshots() -> None:
    """Отменить зависшие чтения без оставшихся сессий и ложных успешных снимков."""
    started = asyncio.Event()
    closed = []

    async def execute(*args):
        started.set()
        await _stall()

    def sessions():
        session = AsyncMock()
        session.__aenter__.return_value = session
        session.execute.side_effect = execute
        session.__aexit__.side_effect = lambda *args: closed.append(True)
        return session

    task = asyncio.create_task(outbox_monitor.monitor_outboxes(sessions, AsyncMock(), MagicMock()))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(closed) == 3
    for queue in ("events", "statements", "tandem"):
        assert registry.get_sample_value("lks_outbox_sample_ok", {"queue": queue}) == 0


def test_dashboard_excludes_failed_and_expired_samples() -> None:
    """Исключить устаревшие значения, даже если процесс продолжает отдавать метрики."""
    path = Path(__file__).resolve().parents[3] / "infra/observability/dashboard.json"
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    expressions = [target["expr"] for panel in dashboard["panels"] for target in panel["targets"]]
    pending = [expr for expr in expressions if "lks_outbox_pending" in expr]
    assert pending
    for expr in pending:
        assert "and (lks_outbox_sample_ok == 1)" in expr
        assert "and (time() - lks_outbox_last_success_timestamp_seconds <= 60)" in expr


def test_sample_expires_without_another_poll(monkeypatch) -> None:
    """Перестать подтверждать просроченный снимок при чтении реестра."""
    clock = MagicMock(return_value=10.0)
    monkeypatch.setattr(outbox_monitor, "monotonic", clock)
    labels = {"queue": "events"}
    outbox_monitor._mark_sample("events", ok=True)
    assert registry.get_sample_value("lks_outbox_sample_ok", labels) == 1
    clock.return_value += 61
    assert registry.get_sample_value("lks_outbox_sample_ok", labels) == 0
