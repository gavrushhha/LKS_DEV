"""Проверка транзакций и блокировок outbox в отдельной PostgreSQL."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.events.outbox import publish
from app.events.relay import relay_one
from app.events.types import GRADE_CREATED, SCHEDULE_SYNC_COMPLETED
from app.models.outbox import OutboxEvent

pytestmark = pytest.mark.integration


async def test_outbox_transactions_and_competing_relays() -> None:
    dsn = os.environ.get("LKS_OUTBOX_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_OUTBOX_TEST_DSN отдельной тестовой PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    marker = str(uuid4())
    try:
        legacy = engine.execution_options(schema_translate_map={"education": "public"})
        async with async_sessionmaker(legacy)() as session:
            await publish(session, SCHEDULE_SYNC_COMPLETED, marker, {"rows": 0})
            assert await session.scalar(
                select(OutboxEvent.id).where(OutboxEvent.subject == marker),
                execution_options={"schema_translate_map": {"education": "education"}},
            )
            await session.rollback()
        async with sessions() as session:
            pending = await session.scalar(
                select(OutboxEvent.id).where(OutboxEvent.published_at.is_(None)).limit(1)
            )
            if pending is not None:
                pytest.skip("Тест требует отдельную БД без ожидающих событий")
            await session.rollback()
            await publish(session, GRADE_CREATED, marker, {"value": "5"})
            await session.flush()
            await session.rollback()
        async with sessions() as session:
            assert await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == marker)) is None
            await session.rollback()
            await publish(session, GRADE_CREATED, marker, {"value": "5"})
            await session.commit()
            event_id = await session.scalar(select(OutboxEvent.id).where(OutboxEvent.subject == marker))
            await session.rollback()

        sent = []

        async def send(event: OutboxEvent) -> None:
            sent.append(event.id)

        async with sessions() as locked, locked.begin():
            await locked.scalar(select(OutboxEvent).where(OutboxEvent.id == event_id).with_for_update())
            assert not await relay_one(sessions, send)

        async def fail(event: OutboxEvent) -> None:
            assert event.id == event_id
            raise ConnectionError("broker unavailable")

        with pytest.raises(ConnectionError):
            await relay_one(sessions, fail)
        async with sessions() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None and event.published_at is None
        assert await relay_one(sessions, send)
        assert sent == [event_id]
        async with sessions() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None and event.published_at is not None
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == marker))
        await engine.dispose()
