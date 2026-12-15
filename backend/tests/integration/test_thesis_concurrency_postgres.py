"""Проверка конкурирующих допусков в изолированной PostgreSQL."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.theses import router
from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import register_exception_handlers
from app.core.lks_db import get_lks_session
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.thesis import ThesisReview, ThesisVersion, ThesisWork

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_concurrent_admission_is_atomic():
    """Зафиксировать только один допуск и одно событие при двух запросах."""
    dsn = os.getenv("LKS_T21_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T21_TEST_DSN отдельной тестовой PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только PostgreSQL с именем *_test")
    schema = "thesis_test_" + uuid4().hex
    engine = create_async_engine(dsn)
    scoped_engine = engine.execution_options(schema_translate_map={"app": schema, "education": schema})
    sessions = async_sessionmaker(scoped_engine, expire_on_commit=False)
    tables = [
        ThesisWork.__table__,
        ThesisVersion.__table__,
        ThesisReview.__table__,
        AuditRecord.__table__,
        OutboxEvent.__table__,
    ]
    created = False
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        async with scoped_engine.begin() as conn:
            for table in tables:
                await conn.run_sync(table.create)
        work_id, version_id, actor_id = uuid4(), uuid4(), uuid4()
        async with sessions.begin() as session:
            session.add(
                ThesisWork(
                    id=work_id,
                    type="course",
                    student_id=uuid4(),
                    supervisor_id=actor_id,
                    status="approved",
                    submitted_version_id=version_id,
                )
            )
            # Без связи ORM порядок INSERT не гарантирован: работа должна существовать до версии.
            await session.flush()
            session.add(
                ThesisVersion(
                    id=version_id, work_id=work_id, n=1, file_id=uuid4(), uploaded_at=datetime.now(UTC)
                )
            )
            await session.flush()
            session.add(
                ThesisReview(
                    id=uuid4(),
                    version_id=version_id,
                    author_id=actor_id,
                    body="Согласовано",
                    decision="approve",
                )
            )

        class Access:
            async def has_access(self, user_id, resource, resource_id, action):
                return (
                    user_id == str(actor_id)
                    and resource == "thesis_work"
                    and resource_id == str(work_id)
                    and action == "thesis_admit"
                )

        async def db_session():
            async with sessions() as session:
                yield session

        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: User(
            id=str(actor_id), login="teacher", roles=("teacher",)
        )
        app.dependency_overrides[get_access_client] = lambda: Access()
        app.dependency_overrides[get_lks_session] = db_session
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            responses = await asyncio.gather(
                client.post(f"/api/v1/theses/{work_id}/admit"), client.post(f"/api/v1/theses/{work_id}/admit")
            )
        assert sorted(response.status_code for response in responses) == [200, 422]
        async with sessions() as session:
            work = await session.get(ThesisWork, work_id)
            events = list(
                await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(work_id)))
            )
            audit = list(await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == work_id)))
            assert work is not None and work.status == "admitted" and work.admitted_at is not None
            assert len(events) == 1 and events[0].event_type == "thesis.admitted"
            assert len(audit) == 1 and audit[0].action == "admit"
    finally:
        if created:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()
