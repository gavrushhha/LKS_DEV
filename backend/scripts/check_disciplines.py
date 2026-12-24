"""Проверка поиска дисциплин и p95 обработки GET-запросов без записи в БД."""

import argparse
import asyncio
import json
import logging
import math
import os
from dataclasses import asdict, dataclass
from time import perf_counter
from uuid import uuid4

from httpx import ASGITransport, AsyncClient, Response
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import BigInteger, cast, select

from app.core.config import settings
from app.core.logging import configure_logging
from app.main import app
from app.models.schedule_dictionary import ScheduleDiscipline
from app.repositories.dictionary_read import discipline_code
from app.schemas.dictionaries import DictionaryItem, DictionarySearch

_ITEMS = TypeAdapter(list[DictionaryItem])


class CheckError(Exception):
    """Невыполненное условие функциональной проверки поиска."""


@dataclass(frozen=True)
class SearchCase:
    """Поисковый сценарий без вывода его строки в отчёт."""

    name: str
    query: str
    empty: bool = False


@dataclass(frozen=True)
class SearchTiming:
    """Замеры обработки API с БД, без сетевого пути между клиентом и API."""

    case: str
    requests: int
    records: int
    p50_ms: float
    p95_ms: float
    max_ms: float


def percentile(values: list[float], fraction: float) -> float:
    """Вычислить процентиль методом ближайшего ранга без изменения исходных замеров."""
    if not values or not 0 < fraction <= 1:
        raise ValueError("Нужны непустые замеры и доля от 0 до 1")
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def checked_items(response: Response) -> list[DictionaryItem]:
    """Проверить HTTP-ответ и происхождение данных, не выводя записи в логи."""
    if response.status_code != 200:
        raise CheckError(f"API вернул HTTP {response.status_code}")
    try:
        items = _ITEMS.validate_json(response.content)
    except ValidationError as exc:
        raise CheckError("Ответ не соответствует DictionaryItem") from exc
    if any(item.source_system != "tandem" for item in items):
        raise CheckError("Замер запрещён на заглушках: нужны данные Т2")
    return items


async def measure_case(
    client: AsyncClient,
    case: SearchCase,
    *,
    requests: int,
    warmup: int,
    limit: int,
) -> SearchTiming:
    """Измерить последовательные запросы после прогрева и проверить каждый ответ."""
    if requests < 1 or warmup < 0 or not 1 <= limit <= 20:
        raise ValueError("Некорректные параметры замера")
    search = DictionarySearch(q=case.query, limit=limit)
    params: dict[str, str | int] = {"limit": limit, "q": search.q}
    samples: list[float] = []
    records = 0
    for index in range(warmup + requests):
        started = perf_counter()
        response = await client.get("/api/v1/dictionaries/disciplines", params=params)
        elapsed = (perf_counter() - started) * 1000
        items = checked_items(response)
        records = len(items)
        truncated = response.headers.get("X-Results-Truncated")
        if truncated not in ("true", "false") or "X-Next-Cursor" in response.headers:
            raise CheckError("Неверные заголовки поиска")
        if records > limit or (truncated == "true" and records != limit) or bool(items) == case.empty:
            raise CheckError("Поиск вернул неверное число результатов")
        query = search.q.lower()
        if any(query not in item.name.lower() and query not in (item.code or "").lower() for item in items):
            raise CheckError("Ответ содержит запись без совпадения")
        if index >= warmup:
            samples.append(elapsed)
    return SearchTiming(
        case=case.name,
        requests=requests,
        records=records,
        p50_ms=percentile(samples, 0.5),
        p95_ms=percentile(samples, 0.95),
        max_ms=max(samples),
    )


async def sample_queries() -> tuple[str, str]:
    """Взять одну пару название/код из локальной БД без обхода справочника через API."""
    code = discipline_code()
    statement = (
        select(ScheduleDiscipline.title, code)
        .where(code.is_not(None))
        .order_by(cast(ScheduleDiscipline.source_id, BigInteger))
        .limit(1)
    )
    async with app.state.dictionary_sessions() as session:
        row = (await session.execute(statement)).first()
    if row is None or not row[0] or not row[0].strip():
        raise CheckError("В БД нет контрольной дисциплины с названием и кодом")
    return row[0].strip()[:200], row[1][:200]


async def run_check(*, requests: int, warmup: int, limit: int, max_p95_ms: float) -> bool:
    """Проверить название, код, отсутствие совпадений и порог p95 на настроенной БД."""
    token = os.environ.get("LKS_CHECK_TOKEN")
    if not token:
        if settings.app_env != "dev":
            raise CheckError("Для проверки вне DEV задайте LKS_CHECK_TOKEN")
        token = uuid4().hex
    logging.getLogger("httpx").setLevel(logging.WARNING)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://local-check",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            title, code = await sample_queries()
            cases = [
                SearchCase("by_name", title),
                SearchCase("by_code", code),
                SearchCase("no_matches", f"__lks_missing_{uuid4().hex}__", empty=True),
            ]
            passed = True
            for case in cases:
                timing = await measure_case(client, case, requests=requests, warmup=warmup, limit=limit)
                within_limit = timing.p95_ms <= max_p95_ms
                print(json.dumps(asdict(timing) | {"passed": within_limit}, ensure_ascii=False), flush=True)
                passed = passed and within_limit
            return passed


def main() -> None:
    """Запустить проверку по настройкам приложения и вернуть ненулевой код при неуспехе."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-p95-ms", type=float, default=200)
    args = parser.parse_args()
    if not 20 <= args.requests <= 10_000 or not 0 <= args.warmup <= 100:
        parser.error("Число запросов — от 20 до 10000, прогрев — от 0 до 100")
    if not 1 <= args.limit <= 20 or not 0 < args.max_p95_ms <= 60_000:
        parser.error("Лимит — от 1 до 20, порог p95 — от 0 до 60000 мс")
    configure_logging("WARNING")
    try:
        passed = asyncio.run(
            run_check(
                requests=args.requests,
                warmup=args.warmup,
                limit=args.limit,
                max_p95_ms=args.max_p95_ms,
            )
        )
    except CheckError as exc:
        print(json.dumps({"passed": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1) from exc
    raise SystemExit(0 if passed else 1)


if __name__ == "__main__":
    main()
