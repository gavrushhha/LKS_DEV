"""Проверки атомарности записи событий и неизменности идентификатора."""

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.events.outbox import publish
from app.events.types import GRADE_CREATED
from app.models.outbox import OutboxEvent


async def test_event_is_committed_and_rolled_back_with_data() -> None:
    """Откат бизнес-изменения также отменяет запись события."""
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"education": None}})
    OutboxEvent.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE changes (id INTEGER PRIMARY KEY)"))
    with Session(engine) as session:
        session.execute(text("INSERT INTO changes VALUES (1)"))
        await publish(session, GRADE_CREATED, "grade-1", {"value": "5"})  # type: ignore[arg-type]
        session.flush()
        session.rollback()
        assert session.execute(text("SELECT count(*) FROM changes")).scalar_one() == 0
        assert session.scalars(select(OutboxEvent)).all() == []
        session.execute(text("INSERT INTO changes VALUES (2)"))
        await publish(session, GRADE_CREATED, "grade-2", {"value": "4"})  # type: ignore[arg-type]
        session.commit()
        event = session.scalars(select(OutboxEvent)).one()
        assert event.event_type == GRADE_CREATED
        assert event.subject == "grade-2"
        assert event.data == {"value": "4"}
        assert event.id is not None and event.published_at is None
        assert session.execute(text("SELECT count(*) FROM changes")).scalar_one() == 1
    engine.dispose()


async def test_unknown_event_is_rejected() -> None:
    """Опечатка в типе не создаёт запись."""
    engine = create_engine("sqlite://")
    with Session(engine) as session, pytest.raises(ValueError):
        await publish(session, "unknown", "id", {})  # type: ignore[arg-type]
    engine.dispose()


def test_outbox_migration_round_trip() -> None:
    """Таблица создаётся миграцией и удаляется при откате."""
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    path = Path(__file__).resolve().parents[2] / "migrations/versions/20261207_01_outbox.py"
    spec = importlib.util.spec_from_file_location("outbox_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"education": None}})
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
            assert "outbox_event" in inspect(connection).get_table_names()
            migration.downgrade()
            assert "outbox_event" not in inspect(connection).get_table_names()
    engine.dispose()
