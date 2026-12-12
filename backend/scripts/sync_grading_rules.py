"""Импортировать только метаданные БРС для явно связанной локальной дисциплины."""

import argparse
import asyncio
import json
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from app.services.grading_rule_import import GradingRuleImporter
from app.source.tandem.client import TandemClient
from app.source.tandem.grading_rules import GradingRuleSource


async def run(offering_id: UUID, journal_guid: UUID, lesson_events: dict[UUID, UUID]) -> None:
    """Открыть настроенные ресурсы и сохранить проверенный снимок без изменений источника."""
    engine = create_lks_engine(settings.lks_db_dsn.get_secret_value())
    source = TandemClient()
    try:
        await source.connect()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with source.read_snapshot() as reader:
            async with sessions.begin() as session:
                imported = await GradingRuleImporter(session, GradingRuleSource(reader)).import_rules(
                    offering_id, journal_guid, lesson_events
                )
        print(f"Импортирован снимок БРС: {imported.revision}")
    finally:
        await source.close()
        await engine.dispose()


def main() -> None:
    """Проверить явные идентификаторы и запустить ограниченную синхронизацию."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offering-id", required=True, type=UUID)
    parser.add_argument("--journal-guid", required=True, type=UUID)
    parser.add_argument(
        "--lesson-events",
        required=True,
        type=Path,
        help="JSON-объект local_lesson_uuid -> source_journal_event_guid",
    )
    args = parser.parse_args()
    raw = json.loads(args.lesson_events.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Ожидается объект соответствий занятий")
    links = {UUID(key): UUID(value) for key, value in raw.items()}
    asyncio.run(run(args.offering_id, args.journal_guid, links))


if __name__ == "__main__":
    main()
