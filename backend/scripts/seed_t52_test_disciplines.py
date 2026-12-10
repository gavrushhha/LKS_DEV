"""Заполнение тестовых дисциплин для проверки поиска и замера p95 (Т5.2)."""

import asyncio
import subprocess
import sys
from pathlib import Path

from sqlalchemy import delete, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging
from app.models.schedule_dictionary import ScheduleDiscipline
from scripts._common import validate_lks_write_dsn

BACKEND = Path(__file__).resolve().parents[1]


async def seed_test_disciplines(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Пересоздать контрольный набор из 10 003 дисциплин в тестовой БД."""
    async with sessions.begin() as session:
        await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        await session.execute(delete(ScheduleDiscipline))
        session.add_all(
            ScheduleDiscipline(source_id=str(i), title=f"Дисциплина {i}", number=str(i), user_code=None)
            for i in range(1, 10_001)
        )
        session.add_all(
            [
                ScheduleDiscipline(
                    source_id="10001", title="История", number="secondary", user_code=" USER-42 "
                ),
                ScheduleDiscipline(
                    source_id="10002",
                    title="Спецсимволы",
                    number="\u2003A_%/\\B\xa0",
                    user_code=" \t\xa0\u2003 ",
                ),
                ScheduleDiscipline(source_id="10003", title="Без кода", number=None, user_code=None),
            ]
        )


async def _seed() -> None:
    """Проверить тестовую БД и заполнить её набором дисциплин для замера p95."""
    if settings.app_env == "prod":
        raise ValueError("Тестовые дисциплины запрещено загружать в prod-окружении")
    dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        raise ValueError("Разрешена только отдельная тестовая PostgreSQL БД с именем *_test")
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        check=True,
    )
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await seed_test_disciplines(sessions)
        print("Заполнено тестовых дисциплин: 10003")
    finally:
        await engine.dispose()


def main() -> None:
    """Запустить заполнение тестовых дисциплин из командной строки."""
    configure_logging(settings.log_level)
    asyncio.run(_seed())


if __name__ == "__main__":
    main()
