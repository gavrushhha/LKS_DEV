"""Идемпотентное заполнение базовых шкал оценивания в БД ЛКС."""

import asyncio
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging
from app.models.grading_scale import GradingScale
from scripts._common import validate_lks_write_dsn

BACKEND = Path(__file__).resolve().parents[1]

BASE_GRADING_SCALES: tuple[dict[str, object], ...] = (
    {
        "id": UUID("22989c54-a40d-4cab-8b29-0e7b753d65b1"),
        "name": "Пятибалльная",
        "values": ["2", "3", "4", "5"],
        "pass_value": "3",
        "brs_thresholds": [
            {"min_points": 0, "grade": "2"},
            {"min_points": 60.5, "grade": "3"},
            {"min_points": 74, "grade": "4"},
            {"min_points": 89.5, "grade": "5"},
        ],
    },
    {
        "id": UUID("394b0e56-bbde-4d83-b42c-5795cfc8469d"),
        "name": "Зачётная",
        "values": ["Не зачтено", "Зачтено"],
        "pass_value": "Зачтено",
        "brs_thresholds": None,
    },
)


async def seed_grading_scales(session: AsyncSession) -> None:
    """Идемпотентно добавить базовые шкалы оценивания в БД ЛКС."""
    statement = (
        postgres_insert(GradingScale)
        .values(list(BASE_GRADING_SCALES))
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await session.execute(statement)


async def _seed() -> None:
    """Применить миграции и идемпотентно добавить базовые шкалы в настроенную БД ЛКС."""
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        check=True,
    )
    engine = create_async_engine(local_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            await seed_grading_scales(session)
        print(f"Базовые шкалы проверены/добавлены: {len(BASE_GRADING_SCALES)}")
    finally:
        await engine.dispose()


def main() -> None:
    """Запустить заполнение базовых шкал из командной строки."""
    configure_logging(settings.log_level)
    asyncio.run(_seed())


if __name__ == "__main__":
    main()
