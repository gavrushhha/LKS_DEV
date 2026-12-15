"""Проверка отката заявки и события в отдельной PostgreSQL."""

import os
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.events.outbox import publish
from app.events.types import REQUEST_SUBMITTED
from app.integrations.access import AccessClient
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.student_requests import RequestAttachment, RequestTemplate, StudentRequest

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


async def test_certificate_http_workflow_with_postgres(client) -> None:
    """Проверить реальную запись заявки и outbox через HTTP в тестовой БД."""
    dsn = os.environ.get("LKS_REQUESTS_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_REQUESTS_TEST_DSN отдельной тестовой PostgreSQL с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    template_id, student_uuid, staff_uuid = uuid4(), uuid4(), uuid4()
    scope = str(uuid4())
    student = User(id=str(student_uuid), login="student", roles=("student",), schedule_group_ids=(scope,))
    staff = User(id=str(staff_uuid), login="staff", roles=("methodist",))
    current = [student]
    request_id = None
    stored: dict[str, bytes] = {}

    async def open_session():
        async with sessions() as session:
            yield session

    async def decision(user_id: str, resource: str, resource_id: str, action: str) -> bool:
        if user_id == student.id:
            return (
                resource == "request_template" and resource_id == str(template_id) and action == "read"
            ) or (resource == "student_request" and request_id is not None and resource_id == str(request_id))
        return user_id == staff.id and resource == "student_request" and resource_id == scope

    class Files:
        """Локальная замена S3 только для проверяемого сценария."""

        async def put(self, key: str, content: bytes, media_type: str) -> None:
            stored[key] = content

        async def get(self, key: str) -> bytes:
            return stored[key]

    access = AccessClient(AsyncMock(has_access=decision))
    app.state.statement_files = Files()
    app.dependency_overrides[get_current_user] = lambda: current[0]
    app.dependency_overrides[get_access_client] = lambda: access
    app.dependency_overrides[get_lks_session] = open_session
    try:
        async with sessions.begin() as session:
            session.add(
                RequestTemplate(
                    id=template_id,
                    code=str(template_id),
                    version=1,
                    title="Справка",
                    kind="study_certificate",
                    fields={"fields": [{"name": "delivery", "type": "string", "required": True}]},
                    is_active=True,
                )
            )
        response = await client.post(
            "/api/v1/certificates/study", json={"template_id": str(template_id), "delivery": "electronic"}
        )
        assert response.status_code == 201, response.text
        request_id = UUID(response.json()["id"])
        response = await client.post(f"/api/v1/student-requests/{request_id}/submit")
        assert response.status_code == 200 and response.json()["status"] == "accepted"
        current[0] = User(id=str(uuid4()), login="other", roles=("student",))
        assert (await client.get(f"/api/v1/student-requests/{request_id}")).status_code == 403
        current[0] = staff
        queue = await client.get("/api/v1/student-requests/queue", params={"scope_id": scope})
        assert queue.status_code == 200 and [item["id"] for item in queue.json()] == [str(request_id)]
        transition = f"/api/v1/student-requests/{request_id}/transition"
        assert (await client.post(transition, json={"status": "in_progress"})).status_code == 200
        assert (await client.post(transition, json={"status": "issued"})).status_code == 409
        uploaded = await client.post(
            f"/api/v1/student-requests/{request_id}/attachments",
            content=b"%PDF-test",
            headers={"Content-Type": "application/pdf"},
        )
        assert uploaded.status_code == 201, uploaded.text
        assert (await client.post(transition, json={"status": "ready"})).status_code == 200
        current[0] = student
        result = await client.get(
            f"/api/v1/student-requests/{request_id}/attachments/{uploaded.json()['id']}"
        )
        assert result.status_code == 200 and result.content == b"%PDF-test"
        current[0] = staff
        assert (await client.post(transition, json={"status": "issued"})).status_code == 200
        async with sessions() as session:
            events = await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(request_id)))
            assert sorted(event.event_type for event in events) == [
                "request.status_changed",
                "request.status_changed",
                "request.status_changed",
                "request.submitted",
            ]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_access_client, None)
        app.dependency_overrides.pop(get_lks_session, None)
        async with sessions.begin() as session:
            if request_id is not None:
                await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == str(request_id)))
                await session.execute(
                    delete(RequestAttachment).where(RequestAttachment.request_id == request_id)
                )
                await session.execute(delete(StudentRequest).where(StudentRequest.id == request_id))
            await session.execute(delete(RequestTemplate).where(RequestTemplate.id == template_id))
        await engine.dispose()
