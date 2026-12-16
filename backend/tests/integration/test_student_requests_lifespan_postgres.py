"""Приёмка заявок через штатный запуск приложения и отдельную PostgreSQL."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.main import create_application
from app.models.outbox import OutboxEvent
from app.models.student_requests import RequestAttachment, RequestTemplate, StudentRequest

pytestmark = pytest.mark.integration


@asynccontextmanager
async def live_client(application, port):
    """Открыть HTTP-сервер на локальном порту с уже запущенным приложением."""
    server = uvicorn.Server(
        uvicorn.Config(
            application,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            log_config=None,
            access_log=False,
            ws="none",
        )
    )
    running = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if running.done():
                    await running
                    pytest.fail("HTTP-сервер остановился до запуска")
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, timeout=10)


@pytest.mark.parametrize("delivery", ["electronic", "paper"])
async def test_certificate_with_application_lifespan(
    tmp_path, monkeypatch, unused_tcp_port, synthetic_pdf, delivery
) -> None:
    """Проверить авторизацию, состояния и файл без подмены сервиса и сессии."""
    dsn = os.environ.get("LKS_REQUESTS_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_REQUESTS_TEST_DSN отдельной тестовой PostgreSQL с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")

    template_id, student_id, staff_id, other_id, teacher_id = (uuid4() for _ in range(5))
    scope = str(uuid4())
    tokens = {
        "student": "test-student",
        "staff": "test-staff",
        "other": "test-other",
        "teacher": "test-teacher",
    }
    users = {"student": student_id, "staff": staff_id, "other": other_id, "teacher": teacher_id}
    principals = [
        {"id": str(student_id), "login": "student", "roles": ["student"], "group_ids": [scope]},
        {"id": str(staff_id), "login": "staff", "roles": ["methodist"]},
        {"id": str(other_id), "login": "other", "roles": ["student"], "group_ids": [scope]},
        {"id": str(teacher_id), "login": "teacher", "roles": ["teacher"]},
    ]
    grants = [
        {
            "user_id": str(student_id),
            "resource": "request_template",
            "resource_id": str(template_id),
            "actions": ["read"],
        },
        {
            "user_id": str(student_id),
            "resource": "student_request",
            "resource_id": "*",
            "actions": ["read", "write", "submit", "delete"],
        },
        {
            "user_id": str(staff_id),
            "resource": "student_request",
            "resource_id": scope,
            "actions": ["read", "write"],
        },
    ]
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "principals": principals,
                "token_hashes": {
                    sha256(token.encode()).hexdigest(): str(users[role]) for role, token in tokens.items()
                },
                "grants": grants,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
    monkeypatch.setattr(settings, "redis_dsn", SecretStr("redis://127.0.0.1:1/0"))
    monkeypatch.setattr(settings, "access_stub_policy_file", str(policy_path))
    monkeypatch.setattr(settings, "statement_s3_bucket", "")
    monkeypatch.setattr(settings, "statement_files_directory", str(tmp_path / "files"))
    monkeypatch.setattr(settings, "schedule_mock_enabled", False)
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")

    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    request_id: UUID | None = None
    try:
        async with sessions.begin() as session:
            session.add(
                RequestTemplate(
                    id=template_id,
                    code=str(template_id),
                    version=1,
                    title="Справка",
                    kind="study_certificate",
                    fields={
                        "fields": [
                            {"name": "delivery", "type": "string", "required": True},
                            {"name": "pickup_location", "type": "string"},
                        ]
                    },
                    is_active=True,
                )
            )
        application = create_application()
        async with application.router.lifespan_context(application):
            async with live_client(application, unused_tcp_port) as client:

                def headers(role: str) -> dict[str, str]:
                    return {"Authorization": f"Bearer {tokens[role]}"}

                assert (await client.get("/api/v1/request-templates")).status_code == 401
                templates = await client.get("/api/v1/request-templates", headers=headers("student"))
                assert templates.status_code == 200 and str(template_id) in [
                    row["id"] for row in templates.json()
                ]
                if delivery == "paper":
                    missing_location = await client.post(
                        "/api/v1/certificates/study",
                        headers=headers("student"),
                        json={"template_id": str(template_id), "delivery": "paper"},
                    )
                    assert missing_location.status_code == 422
                answers = {"template_id": str(template_id), "delivery": delivery}
                if delivery == "paper":
                    answers["pickup_location"] = "Учебный офис"
                created = await client.post(
                    "/api/v1/certificates/study",
                    headers=headers("student"),
                    json=answers,
                )
                assert created.status_code == 201, created.text
                request_id = UUID(created.json()["id"])
                path = f"/api/v1/student-requests/{request_id}"
                assert (await client.post(f"{path}/submit", headers=headers("student"))).status_code == 200
                assert (await client.get(path, headers=headers("other"))).status_code == 403
                assert (await client.get(path, headers=headers("teacher"))).status_code == 403
                assert (
                    await client.patch(path, headers=headers("student"), json={"answers": {}})
                ).status_code == 409
                queue = await client.get(
                    "/api/v1/student-requests/queue", params={"scope_id": scope}, headers=headers("staff")
                )
                assert queue.status_code == 200 and [row["id"] for row in queue.json()] == [str(request_id)]
                transition = f"{path}/transition"
                assert (
                    await client.post(transition, headers=headers("staff"), json={"status": "in_progress"})
                ).status_code == 200
                if delivery == "electronic":
                    assert (
                        await client.post(transition, headers=headers("staff"), json={"status": "ready"})
                    ).status_code == 409
                    uploaded = await client.post(
                        f"{path}/attachments",
                        headers={**headers("staff"), "Content-Type": "application/pdf"},
                        content=synthetic_pdf,
                    )
                    assert uploaded.status_code == 201, uploaded.text
                assert (
                    await client.post(transition, headers=headers("staff"), json={"status": "ready"})
                ).status_code == 200
                if delivery == "electronic":
                    result = await client.get(
                        f"{path}/attachments/{uploaded.json()['id']}", headers=headers("student")
                    )
                    assert result.status_code == 200 and result.content == synthetic_pdf
                assert (
                    await client.post(transition, headers=headers("staff"), json={"status": "issued"})
                ).status_code == 200
        async with sessions() as session:
            events = await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(request_id)))
            assert sorted(event.event_type for event in events) == [
                "request.status_changed",
                "request.status_changed",
                "request.status_changed",
                "request.submitted",
            ]
    finally:
        async with sessions.begin() as session:
            if request_id is not None:
                await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == str(request_id)))
                await session.execute(
                    delete(RequestAttachment).where(RequestAttachment.request_id == request_id)
                )
                await session.execute(delete(StudentRequest).where(StudentRequest.id == request_id))
            await session.execute(delete(RequestTemplate).where(RequestTemplate.id == template_id))
        await engine.dispose()
