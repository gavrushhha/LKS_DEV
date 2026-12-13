"""Предпроверка личной карты ведомости без записи, экспорта строк или вызова шины."""

import argparse
import asyncio
import json
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.services.statement_rating import TandemStatementRating
from app.source.tandem.client import TandemClient
from app.source.tandem.statement_reader import TandemStatementSource


async def check(source_guid: UUID, *, calculate: bool = False) -> dict[str, object]:
    """Проверить фактические пути и при необходимости применимость общего расчёта."""
    engine = create_lks_engine(settings.lks_db_dsn.get_secret_value())
    client = TandemClient()
    try:
        async with async_sessionmaker(engine)() as session:
            async with session.begin():
                snapshot = await TandemStatementSource(client, settings.statement_bindings_file).get(
                    source_guid, session=session
                )
                if calculate:
                    snapshot = await TandemStatementRating(settings.statement_rating_bindings_file).refresh(
                        snapshot, session=session
                    )
                result: dict[str, object] = {
                    "valid": True,
                    "kind": snapshot.kind,
                    "rows": len(snapshot.rows),
                    "calculation_checked": calculate,
                }
                await session.rollback()
                return result
    finally:
        await client.close()
        await engine.dispose()


def main() -> None:
    """Вывести только обезличенный результат, не SQL, параметры или содержимое строк."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-guid", required=True, type=UUID)
    parser.add_argument("--calculate", action="store_true")
    args = parser.parse_args()
    try:
        result = asyncio.run(check(args.source_guid, calculate=args.calculate))
    except ApiError as exc:
        print(json.dumps({"valid": False, "code": exc.code}))
        raise SystemExit(1) from None
    except Exception as exc:
        print(json.dumps({"valid": False, "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
