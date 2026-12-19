"""Синхронизация учебного плана из подтверждённого представления источника."""

import argparse
import asyncio
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.services.curriculum_sync import sync_curriculum_plan
from app.source.tandem.client import TandemClient
from app.source.tandem.curriculum import TandemCurriculumSource
from scripts._common import validate_lks_write_dsn


async def sync(student_id: UUID, year: int, view: str) -> str:
    """Выполнить один синк, используя раздельные подключения чтения и записи."""
    tandem = TandemClient()
    source = TandemCurriculumSource(tandem, view)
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
    parser.add_argument("--view", required=True, help="имя проверенного представления schema.name")
    args = parser.parse_args()
    try:
        print(asyncio.run(sync(args.student_id, args.year, args.view)))
    except ApiError as exc:
        parser.exit(1, f"{exc.code}: {exc.title}\n")
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
