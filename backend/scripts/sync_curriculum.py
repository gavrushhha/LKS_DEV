"""Синхронизация учебного плана через read-only источник."""

import argparse
import asyncio
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.services.curriculum_sync import sync_curriculum_plan
from app.source.tandem.client import TandemClient
from app.source.tandem.curriculum import CurriculumSource, TandemCurriculumSource
from app.source.tandem.curriculum_native import NativeCurriculumRules, NativeTandemCurriculumSource
from scripts._common import validate_lks_write_dsn


async def sync(
    student_id: UUID,
    year: int,
    view: str | None = None,
    *,
    rules: NativeCurriculumRules | None = None,
) -> str:
    """Выполнить один синк, используя раздельные подключения чтения и записи."""
    tandem = TandemClient()
    source: CurriculumSource
    if view is not None and rules is None:
        source = TandemCurriculumSource(tandem, view)
    elif rules is not None and view is None and rules.year == year:
        source = NativeTandemCurriculumSource(tandem, rules)
    else:
        raise ValueError("Укажите один источник и проверьте соответствие года правилам")
    engine = create_lks_engine(validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value()))
    sessions = async_sessionmaker(engine)
    try:
        async with sessions.begin() as session:
            result = await sync_curriculum_plan(session, source, student_id, year)
            return result.status
    finally:
        try:
            await tandem.close()
        finally:
            await engine.dispose()


def main() -> None:
    """Проверить параметры запуска и вывести состояние синхронизации."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--student-id", required=True, type=UUID)
    parser.add_argument("--year", required=True, type=int, choices=range(1900, 10000), metavar="YEAR")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--view", help="имя проверенного представления schema.name")
    modes.add_argument(
        "--rules", type=Path, help="JSON с подтверждёнными правилами ОП для чтения таблиц Тандема"
    )
    args = parser.parse_args()
    try:
        rules = None
        if args.rules is not None:
            try:
                rules = NativeCurriculumRules.model_validate_json(args.rules.read_bytes())
            except (OSError, ValueError):
                parser.exit(2, "Не удалось прочитать подтверждённые правила ОП\n")
        print(asyncio.run(sync(args.student_id, args.year, args.view, rules=rules)))
    except ApiError as exc:
        parser.exit(1, f"{exc.code}: {exc.title}\n")
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
