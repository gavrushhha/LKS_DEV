"""Импорт закреплений дисциплин из Тандема за один учебный период."""

import argparse
import asyncio
from uuid import UUID

from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.core.logging import get_logger
from app.services.course_sync import sync_courses
from app.source.tandem.client import TandemClient
from app.source.tandem.courses import TandemCourseSource
from scripts._common import validate_lks_write_dsn

logger = get_logger(__name__)


async def sync(teacher_id: UUID, period_id: UUID) -> int:
    """Синхронизировать одну область с раздельными подключениями источника и ЛКС."""
    dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    source = make_url(settings.tandem_db_dsn.get_secret_value())
    target = make_url(dsn)
    if (source.host, source.port or 5432, source.database) == (
        target.host,
        target.port or 5432,
        target.database,
    ):
        raise ValueError("Нужны разные базы источника и ЛКС")
    engine = create_lks_engine(dsn)
    client = TandemClient()
    logger.info("course_sync_started")
    try:
        async with async_sessionmaker(engine).begin() as session:
            count = await sync_courses(session, TandemCourseSource(client), teacher_id, period_id)
        logger.info("course_sync_completed", assignments=count)
        return count
    finally:
        try:
            await client.close()
        finally:
            await engine.dispose()


def main() -> None:
    """Проверить аргументы и выполнить импорт без вывода идентификаторов и реквизитов."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--teacher-id", type=UUID, required=True)
    parser.add_argument("--period-id", type=UUID, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(sync(args.teacher_id, args.period_id))
    except (ApiError, SQLAlchemyError, ValueError, OSError, TimeoutError) as exc:
        logger.error("course_sync_failed", error_type=type(exc).__name__)
        parser.exit(1, (exc.title if isinstance(exc, ApiError) else "Ошибка импорта закреплений") + "\n")


if __name__ == "__main__":
    main()
