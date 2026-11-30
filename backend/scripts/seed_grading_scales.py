"""Заполнение тестовых шкал оценивания для локальной разработки и стендов без prod."""

import asyncio
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging
from app.models.grading_scale import GradingScale
from scripts._common import validate_lks_write_dsn

TEST_GRADING_SCALES: tuple[dict[str, object], ...] = (
    {
        "id": UUID("22989c54-a40d-4cab-8b29-0e7b753d65b1"),
        "name": "Пятибалльная (тестовая)",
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
        "name": "Зачётная (тестовая)",
        "values": ["Не зачтено", "Зачтено"],
        "pass_value": "Зачтено",
        "brs_thresholds": None,
    },
)


async def seed_grading_scales(session: AsyncSession) -> None:
    """Идемпотентно добавить тестовые шкалы оценивания в БД ЛКС."""
    statement = (
        postgres_insert(GradingScale)
        .values(list(TEST_GRADING_SCALES))
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await session.execute(statement)


async def _seed() -> None:
    """Проверить окружение и записать тестовые шкалы в настроенную БД ЛКС."""
    if settings.app_env == "prod":
        raise ValueError("Тестовые шкалы запрещено загружать в prod-окружении")
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    engine = create_async_engine(local_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            await seed_grading_scales(session)
        print(f"Добавлены тестовые шкалы (пропущены существующие): {len(TEST_GRADING_SCALES)}")
    finally:
        await engine.dispose()


def main() -> None:
    """Запустить заполнение тестовых шкал из командной строки."""
    configure_logging(settings.log_level)
    asyncio.run(_seed())


if __name__ == "__main__":
    main()
