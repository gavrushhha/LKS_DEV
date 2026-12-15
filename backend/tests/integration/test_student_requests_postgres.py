"""Проверка отката заявки и события в отдельной PostgreSQL."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.events.outbox import publish
from app.events.types import REQUEST_SUBMITTED
from app.models.outbox import OutboxEvent
from app.models.student_requests import RequestTemplate, StudentRequest

pytestmark = pytest.mark.integration


async def test_request_and_event_rollback_together() -> None:
    dsn = os.environ.get("LKS_REQUESTS_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_REQUESTS_TEST_DSN отдельной тестовой PostgreSQL с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    template_id, item_id = uuid4(), uuid4()
    try:
        async with sessions() as session:
            session.add(
                RequestTemplate(
                    id=template_id,
                    code=str(template_id),
                    version=1,
                    title="Тест",
                    kind="test",
                    fields={"fields": []},
                    is_active=True,
                )
            )
            await session.flush()
            session.add(
                StudentRequest(
                    id=item_id,
                    template_id=template_id,
                    student_id=uuid4(),
                    scope_id="test-group",
                    status="accepted",
                    template_snapshot={"fields": []},
                    answers={},
                )
            )
            await publish(session, REQUEST_SUBMITTED, str(item_id), {"status": "accepted"})
            await session.flush()
            await session.rollback()
        async with sessions() as session:
            assert await session.get(StudentRequest, item_id) is None
            assert (
                await session.scalar(select(OutboxEvent).where(OutboxEvent.subject == str(item_id))) is None
            )
    finally:
        await engine.dispose()
