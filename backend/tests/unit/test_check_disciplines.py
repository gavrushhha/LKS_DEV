"""Проверки воспроизводимого замера готовности и p95 поиска дисциплин."""

import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import Request, Response

from scripts import check_disciplines
from scripts.check_disciplines import (
    CheckError,
    SearchCase,
    SearchTiming,
    checked_items,
    measure_case,
    percentile,
)


def test_percentile_uses_nearest_rank_without_mutating_samples():
    """Проверить формулу p95 и отсутствие изменения исходного порядка замеров."""
    values = list(range(100, 0, -1))
    assert percentile(values, 0.95) == 95
    assert percentile(values, 0.5) == 50
    assert values[0] == 100
    with pytest.raises(ValueError):
        percentile([], 0.95)


@pytest.mark.parametrize(
    "status,payload",
    [
        (503, {"code": "schedule_source_unavailable"}),
        (200, [{"id": "1", "name": "Тест", "source_system": "mock"}]),
        (200, {"items": []}),
    ],
)
def test_check_rejects_failures_and_mock_responses(status, payload):
    """Не подтверждать готовность на ошибках, неверном контракте или заглушках."""
    response = Response(status, json=payload, request=Request("GET", "http://test"))
    with pytest.raises(CheckError):
        checked_items(response)


async def test_warmup_is_not_counted_as_measured_requests():
    """Отделить прогрев от числа измеренных запросов и проверить параметры поиска."""
    client = AsyncMock()
    payload = [{"id": "1", "name": "Название", "code": "42", "source_system": "tandem"}]
    client.get.return_value = Response(
        200, content=json.dumps(payload).encode(), headers={"X-Results-Truncated": "false"}
    )
    result = await measure_case(client, SearchCase("code", "42"), requests=20, warmup=3, limit=20)
    assert client.get.await_count == 23
    assert result.requests == 20
    assert result.records == 1
    assert result.max_ms >= result.p95_ms >= result.p50_ms >= 0
    assert client.get.await_args.kwargs["params"] == {"limit": 20, "q": "42"}


async def test_measurement_preserves_precision_at_slo_boundary(monkeypatch):
    """Не округлять фактическое превышение порога до успешного p95=200."""
    client = AsyncMock()
    client.get.return_value = Response(200, json=[], headers={"X-Results-Truncated": "false"})
    clock = iter([0.0, 0.2000004] * 20)
    monkeypatch.setattr(check_disciplines, "perf_counter", lambda: next(clock))
    result = await measure_case(
        client, SearchCase("empty", "missing", empty=True), requests=20, warmup=0, limit=20
    )
    assert result.p95_ms > 200


@pytest.mark.parametrize(
    "headers", [{}, {"X-Results-Truncated": "yes"}, {"X-Next-Cursor": "1", "X-Results-Truncated": "true"}]
)
async def test_check_rejects_invalid_headers(headers):
    """Не считать успешным ответ с курсором или неверным признаком усечения."""
    client = AsyncMock()
    client.get.return_value = Response(200, json=[], headers=headers)
    with pytest.raises(CheckError):
        await measure_case(client, SearchCase("empty", "x", empty=True), requests=1, warmup=0, limit=20)


async def test_check_uses_literal_bounded_queries_and_unrounded_threshold(monkeypatch, capsys):
    """Проверить длинный код, Unicode и строгий порог без настоящих сетевых запросов."""
    payload = [{"id": "1", "name": "Straße", "code": "ß" + "X" * 210, "source_system": "tandem"}]
    client = AsyncMock()
    client.__aenter__.return_value = client
    session = AsyncMock()
    session.execute.return_value = Mock(first=Mock(return_value=("Straße", payload[0]["code"])))
    sessions = Mock(return_value=nullcontext(session))
    monkeypatch.setattr(check_disciplines.app.state, "dictionary_sessions", sessions, raising=False)
    monkeypatch.setattr(check_disciplines, "AsyncClient", Mock(return_value=client))
    monkeypatch.setattr(check_disciplines.app.router, "lifespan_context", lambda app: nullcontext())
    measure = AsyncMock(return_value=SearchTiming("case", 20, 1, 100, 200.0004, 201))
    monkeypatch.setattr(check_disciplines, "measure_case", measure)
    monkeypatch.setenv("LKS_CHECK_TOKEN", "test")
    assert not await check_disciplines.run_check(requests=20, warmup=0, limit=20, max_p95_ms=200)
    cases = [call.args[1] for call in measure.await_args_list]
    assert cases[0].query == "Straße"
    assert cases[1].query == payload[0]["code"][:200]
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(not report["passed"] and report["p95_ms"] > 200 for report in reports)


@pytest.mark.parametrize("field", ["name", "code"])
async def test_measurement_trims_query_after_shortening(field):
    """Сравнить название и код с той же подстрокой, что получает API после обрезки."""
    prefix = "а" * 199
    source = prefix + " х"
    payload = [
        {"id": str(index), "source_system": "tandem", "name": "Тест", field: value}
        for index, value in enumerate((source, prefix + "б"), 1)
    ]
    client = AsyncMock()
    client.get.return_value = Response(200, json=payload, headers={"X-Results-Truncated": "false"})
    result = await measure_case(client, SearchCase(field, source[:200]), requests=1, warmup=0, limit=20)
    assert result.records == 2
    assert client.get.await_args.kwargs["params"]["q"] == prefix
