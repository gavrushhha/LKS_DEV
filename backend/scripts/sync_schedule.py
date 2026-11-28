"""Ручная загрузка расписания Тандема в локальную БД ЛКС."""

import argparse
import asyncio
from datetime import date
from typing import cast

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.services.snapshot_sync import sync_schedule_snapshot
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import FilterKind, TandemScheduleReader


def main() -> None:
    """Разобрать параметры и запустить одну загрузку расписания."""
    parser = argparse.ArgumentParser(description="Загрузить область расписания в БД ЛКС")
    parser.add_argument("kind", choices=("group", "teacher", "room", "student"))
    parser.add_argument("source_id", type=int)
    parser.add_argument("date_from", type=date.fromisoformat)
    parser.add_argument("date_to", type=date.fromisoformat)
    args = parser.parse_args()
    asyncio.run(_sync(cast(FilterKind, args.kind), args.source_id, args.date_from, args.date_to))


async def _sync(kind: FilterKind, source_id: int, date_from: date, date_to: date) -> None:
    """Прочитать источник и сохранить один снимок в локальной базе."""
    local_dsn = settings.lks_db_dsn.get_secret_value()
    if (make_url(local_dsn).database or "").lower() in {"unisirius", "nsisirius"}:
        raise ValueError("Для записи нужна отдельная БД ЛКС")
    engine = create_async_engine(local_dsn)
    client = TandemClient()
    try:
        await client.connect()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            snapshot_id = await sync_schedule_snapshot(
                TandemScheduleReader(client), session, kind, source_id, date_from, date_to
            )
        print(f"Снимок сохранён: {snapshot_id}")
    finally:
        await client.close()
        await engine.dispose()


if __name__ == "__main__":
    main()
