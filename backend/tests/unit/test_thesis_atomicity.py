"""Проверки атомарности рецензирования и допуска."""

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import theses
from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import register_exception_handlers
from app.core.lks_db import get_lks_session
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.thesis import ThesisReview, ThesisVersion, ThesisWork


class Access:
    """Подтвердить разрешение на действие в тесте."""

    async def has_access(self, user_id, resource, resource_id, action):
        return True


class SessionAdapter:
    """Передать запросы и изменения в настоящую SQLite-сессию."""

    def __init__(self, session):
        self.session = session

    def add(self, obj):
        self.session.add(obj)

    def add_all(self, objects):
        self.session.add_all(objects)

    async def scalar(self, query):
        return self.session.scalar(query)

    async def commit(self):
        self.session.commit()


@pytest.mark.parametrize("action", ["review", "admit"])
@pytest.mark.asyncio
async def test_failure_after_outbox_insert_rolls_back_everything(monkeypatch, action):
    """При ошибке не сохранять статус, аудит, рецензию или событие."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    for table in (
        ThesisWork.__table__,
        ThesisVersion.__table__,
        ThesisReview.__table__,
        AuditRecord.__table__,
        OutboxEvent.__table__,
    ):
        table.create(engine)
    work_id, version_id, actor_id = uuid4(), uuid4(), uuid4()
    initial_status = "submitted" if action == "review" else "approved"
    with Session(engine) as session:
        session.add(
            ThesisWork(
                id=work_id,
                type="course",
                student_id=uuid4(),
                supervisor_id=actor_id,
                status=initial_status,
                submitted_version_id=version_id,
            )
        )
        session.add(
            ThesisVersion(id=version_id, work_id=work_id, n=1, file_id=uuid4(), uploaded_at=datetime.now(UTC))
        )
        if action == "admit":
            session.add(
                ThesisReview(
                    id=uuid4(),
                    version_id=version_id,
                    author_id=actor_id,
                    body="Согласовано",
                    decision="approve",
                )
            )
        session.commit()

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: User(
        id=str(actor_id), login="teacher", roles=("teacher",)
    )
    app.dependency_overrides[get_access_client] = lambda: Access()

    async def database_session():
        with Session(engine, expire_on_commit=False) as session:
            yield SessionAdapter(session)

    app.dependency_overrides[get_lks_session] = database_session
    real_publish = theses.publish

    async def fail_after_publish(session, event_type, subject, data):
        await real_publish(session, event_type, subject, data)
        raise RuntimeError("проверка отката")

    monkeypatch.setattr(theses, "publish", fail_after_publish)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        base = f"/api/v1/theses/{work_id}"
        if action == "review":
            response = await client.post(
                f"{base}/versions/{version_id}/reviews", json={"body": "OK", "decision": "approve"}
            )
        else:
            response = await client.post(f"{base}/admit")
        assert response.status_code == 500

    with Session(engine) as session:
        work = session.get(ThesisWork, work_id)
        assert work is not None and work.status == initial_status and work.admitted_at is None
        assert session.scalars(select(OutboxEvent)).all() == []
        assert session.scalars(select(AuditRecord)).all() == []
        assert len(session.scalars(select(ThesisReview)).all()) == (1 if action == "admit" else 0)
    engine.dispose()
