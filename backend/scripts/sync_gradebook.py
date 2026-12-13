"""Наполнить локальную зачётку по проверенной карте аттестации и журналу."""

import argparse
import asyncio
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging
from app.integrations.strict_json import load_unique_json
from app.services.gradebook_projection import JournalGradebookInput, refresh_journal_gradebook
from app.services.statement_rating import TandemStatementRating


async def run(study: JournalGradebookInput) -> int:
    """Выполнить синхронизацию в одной транзакции БД ЛКС."""
    engine = create_lks_engine(settings.lks_db_dsn.get_secret_value())
    try:
        async with async_sessionmaker(engine)() as session, session.begin():
            return await refresh_journal_gradebook(
                session, study, TandemStatementRating(settings.statement_rating_bindings_file)
            )
    finally:
        await engine.dispose()


def main() -> None:
    """Запустить наполнение и отобразить результат без данных студентов."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapping", required=True, type=Path, help="Путь к проверенной карте аттестации")
    args = parser.parse_args()
    try:
        study = JournalGradebookInput.model_validate(
            load_unique_json(args.mapping.read_text(encoding="utf-8-sig"))
        )
        with redirect_stdout(sys.stderr):
            configure_logging(settings.log_level)
            students = asyncio.run(run(study))
    except ApiError as exc:
        print(json.dumps({"synced": False, "code": exc.code}))
        raise SystemExit(1) from None
    except Exception as exc:
        print(json.dumps({"synced": False, "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
    print(json.dumps({"synced": True, "students": students}))


if __name__ == "__main__":
    main()
