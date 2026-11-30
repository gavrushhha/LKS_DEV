"""Ручная загрузка справочников расписания Тандема в БД ЛКС."""

import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.logging import configure_logging
from app.services.schedule_dictionary import sync_dictionary_batch
from app.source.tandem.client import TandemClient
from app.source.tandem.dictionary_reader import TandemDictionaryReader
from scripts._common import validate_lks_write_dsn


async def _sync() -> None:
    """Сохранить группы, преподавателей, аудитории и дисциплины в БД ЛКС."""
    local_dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    engine = create_async_engine(local_dsn)
    client = TandemClient()
    try:
        await client.connect()
        reader = TandemDictionaryReader(client)
        sessions = async_sessionmaker(
            engine.execution_options(schema_translate_map={"education": settings.schedule_db_schema}),
            expire_on_commit=False,
        )
        async with sessions() as session:
            for kind in ("group", "teacher", "room", "discipline"):
                cursor = None
                total = 0
                while True:
                    result = await sync_dictionary_batch(
                        reader, session, kind, after_id=cursor, page_size=200, max_pages=10
                    )
                    total += result.records
                    if result.complete:
                        break
                    cursor = result.next_after_id
                    if cursor is None:
                        raise ValueError("Не получен курсор продолжения справочника")
                print(f"{kind}: сохранено записей {total}")
    finally:
        await client.close()
        await engine.dispose()


def main() -> None:
    """Запустить загрузку справочников из командной строки."""
    configure_logging(settings.log_level)
    asyncio.run(_sync())


if __name__ == "__main__":
    main()
