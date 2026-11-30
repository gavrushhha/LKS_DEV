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
    """Отделить прогрев от числа измеренных запросов и проверить параметры страницы."""
    client = AsyncMock()
    payload = [{"id": "1", "name": "Название", "code": "42", "source_system": "tandem"}]
    client.get.return_value = Response(200, content=json.dumps(payload).encode())
    result = await measure_case(client, SearchCase("code", "42", "1"), requests=20, warmup=3, limit=50)
    assert client.get.await_count == 23
    assert result.requests == 20
    assert result.records == 1
    assert result.max_ms >= result.p95_ms >= result.p50_ms >= 0
    assert client.get.await_args.kwargs["params"] == {"limit": 50, "q": "42"}


async def test_measurement_preserves_precision_at_slo_boundary(monkeypatch):
    """Не округлять фактическое превышение порога до успешного p95=200."""
    client = AsyncMock()
    client.get.return_value = Response(200, json=[])
    clock = iter([0.0, 0.2000004] * 20)
    monkeypatch.setattr(check_disciplines, "perf_counter", lambda: next(clock))
    result = await measure_case(client, SearchCase("empty", empty=True), requests=20, warmup=0, limit=50)
    assert result.p95_ms > 200


@pytest.mark.parametrize("found", [True, False])
async def test_expected_record_beyond_first_page(found):
    """Проверить частые совпадения, скрывающие искомую запись за первой страницей."""
    client = AsyncMock()
    first = Response(200, json=[{"id": "1", "name": "42", "source_system": "tandem"}])
    verification = Response(
        200,
        json=[{"id": "100", "name": "42", "source_system": "tandem"}] if found else [],
    )
    client.get.side_effect = [first] * 20 + [verification]
    case = SearchCase("code", "42", "100")
    if found:
        result = await measure_case(client, case, requests=20, warmup=0, limit=1)
        assert result.requests == 20
    else:
        with pytest.raises(CheckError, match="Поиск не нашёл"):
            await measure_case(client, case, requests=20, warmup=0, limit=1)
    assert client.get.await_args.kwargs["params"] == {"q": "42", "limit": 1, "after_id": "99"}


async def test_check_uses_literal_bounded_queries_and_unrounded_threshold(monkeypatch, capsys):
    """Проверить длинный код, Unicode и строгий порог без настоящих сетевых запросов."""
    payload = [{"id": "1", "name": "Straße", "code": "ß" + "X" * 210, "source_system": "tandem"}]
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.return_value = Response(200, json=payload)
    monkeypatch.setattr(check_disciplines, "AsyncClient", Mock(return_value=client))
    monkeypatch.setattr(check_disciplines.app.router, "lifespan_context", lambda app: nullcontext())
    measure = AsyncMock(return_value=SearchTiming("case", 20, 1, 100, 200.0004, 201))
    monkeypatch.setattr(check_disciplines, "measure_case", measure)
    monkeypatch.setenv("LKS_CHECK_TOKEN", "test")
    assert not await check_disciplines.run_check(requests=20, warmup=0, limit=50, max_p95_ms=200)
    cases = [call.args[1] for call in measure.await_args_list]
    assert cases[1].query == "Straße"
    assert cases[2].query == payload[0]["code"][:200]
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(not report["passed"] and report["p95_ms"] > 200 for report in reports)


async def test_check_finds_coded_item_beyond_first_page(monkeypatch):
    """Искать дисциплину с кодом на последующих страницах, если на первой странице кодов нет."""
    page1 = Response(
        200,
        json=[{"id": "1", "name": "Без кода", "source_system": "tandem"}],
        headers={"X-Next-Cursor": "1"},
    )
    page2 = Response(
        200,
        json=[{"id": "2", "name": "С кодом", "code": "CODE-2", "source_system": "tandem"}],
    )
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.side_effect = [page1, page2]
    monkeypatch.setattr(check_disciplines, "AsyncClient", Mock(return_value=client))
    monkeypatch.setattr(check_disciplines.app.router, "lifespan_context", lambda app: nullcontext())
    measure = AsyncMock(return_value=SearchTiming("case", 20, 1, 10, 20, 30))
    monkeypatch.setattr(check_disciplines, "measure_case", measure)
    monkeypatch.setenv("LKS_CHECK_TOKEN", "test")

    assert await check_disciplines.run_check(requests=20, warmup=0, limit=50, max_p95_ms=200)
    cases = [call.args[1] for call in measure.await_args_list]
    assert cases[2].query == "CODE-2"
    assert cases[2].expected_id == "2"
