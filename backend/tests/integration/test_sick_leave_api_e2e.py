"""Сквозная приёмка справок через HTTP/TCP, PostgreSQL, S3 и журнал событий."""

import asyncio
import json
import os
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
import uvicorn
from pydantic import SecretStr
from sqlalchemy import select
from test_sick_leave_api_postgres import PAYLOAD
from test_sick_leave_api_postgres import api as api
from test_sick_leave_api_postgres import api_dsn as api_dsn
from test_sick_leave_api_postgres import journal_absences as journal_absences
from test_sick_leave_api_postgres import staff_directory as staff_directory

from app.core.access_deps import get_access_client
from app.core.config import settings
from app.core.deps import get_current_user
from app.core.lks_db import get_lks_session
from app.events.relay import cloud_event, relay_one
from app.events.types import NOTIFICATION_REQUESTED, SICK_LEAVE_SUBMITTED
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubGrant, StubPolicy, StubPrincipal
from app.integrations.sick_leave_files import S3SickLeaveFiles, get_sick_leave_files
from app.integrations.sick_leave_recipients import FileSickLeaveDirectory
from app.main import app
from app.models.journal import Attendance, AuditRecord
from app.models.outbox import OutboxEvent
from app.models.sick_leave import SickLeave, SickLeaveLesson, SickLeaveNotificationBatch
from app.services.sick_leave_notifications import prepare_one

pytestmark = pytest.mark.e2e


def _headers(role="student"):
    return {"Authorization": f"Bearer acceptance-{role}"}


@pytest.fixture
async def acceptance(api, journal_absences, staff_directory, monkeypatch, unused_tcp_port, tmp_path):
    """Подключить штатные зависимости к тестовым ресурсам и открыть настоящий HTTP-порт."""
    values = {
        name: os.getenv(f"LKS_SICK_LEAVE_S3_TEST_{suffix}", os.getenv(f"LKS_T21_S3_TEST_{suffix}", ""))
        for name, suffix in {
            "bucket": "BUCKET",
            "endpoint_url": "ENDPOINT",
            "access_key": "ACCESS_KEY",
            "secret_key": "SECRET_KEY",
        }.items()
    }
    if not all(values.values()):
        pytest.skip("Нужен выделенный S3 для сквозной приёмки справок")
    assert values["bucket"].endswith("-test"), "Разрешён только тестовый bucket"
    for name, value in values.items():
        monkeypatch.setattr(
            settings, f"sick_leave_s3_{name}", SecretStr(value) if name.endswith("key") else value
        )
    identities = {
        "student": api.actor,
        "other": api.other,
        "teacher": journal_absences.teacher,
        "curator": staff_directory.curator,
        "deanery": staff_directory.dean,
        "outsider": staff_directory.outsider,
    }
    grants = [
        StubGrant(
            user_id=identities[role],
            resource="student",
            resource_id=str(identities[role]),
            actions=("sick_leave_create", "sick_leave_read", "sick_leave_submit", "sick_leave_download"),
        )
        for role in ("student", "other")
    ]
    for role in ("teacher", "curator", "deanery", "outsider"):
        grants.append(
            StubGrant(
                user_id=identities[role],
                resource="group",
                resource_id=staff_directory.other_group if role == "outsider" else journal_absences.group,
                actions=("sick_leave_read", "sick_leave_download", "write"),
            )
        )
    grants.append(
        StubGrant(
            user_id=identities["teacher"],
            resource="offering",
            resource_id=str(journal_absences.offering),
            actions=("sick_leave_read", "sick_leave_download", "write"),
        )
    )
    provider = StubAccessProvider(
        StubPolicy(
            principals=tuple(
                StubPrincipal(
                    id=identifier,
                    login=role,
                    roles=("student" if role == "other" else "curator" if role == "outsider" else role,),
                )
                for role, identifier in identities.items()
            ),
            token_hashes={
                sha256(f"acceptance-{role}".encode()).hexdigest(): identifier
                for role, identifier in identities.items()
            },
            grants=tuple(grants),
        )
    )
    for dependency in (get_current_user, get_access_client, get_lks_session, get_sick_leave_files):
        monkeypatch.delitem(app.dependency_overrides, dependency)
    app.state.access_stub, app.state.access_client = provider, AccessClient(provider)
    app.state.db_sessions = api.sessions
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=unused_tcp_port,
            lifespan="off",
            log_config=None,
            access_log=False,
            ws="none",
        )
    )
    running = asyncio.create_task(server.serve())
    files = []
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if running.done():
                    await running
                    pytest.fail("HTTP-сервер остановился до запуска")
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{unused_tcp_port}", timeout=10, trust_env=False
        ) as client:
            yield SimpleNamespace(
                client=client,
                sessions=api.sessions,
                actor=api.actor,
                journal=journal_absences,
                directory=staff_directory,
                identities=identities,
                files=files,
                log=tmp_path / "delivered.jsonl",
            )
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, timeout=10)
        storage = S3SickLeaveFiles()._client()
        try:
            for file_id in files:
                for folder in ("uploads", "submitted"):
                    storage.delete_object(Bucket=values["bucket"], Key=f"sick-leaves/{folder}/{file_id}")
        finally:
            storage.close()


async def _upload(case, media_type="application/pdf", content=b"%PDF-1.7\ntest"):
    response = await case.client.post(
        "/api/v1/sick-leaves",
        headers=_headers(),
        json=PAYLOAD | {"media_type": media_type, "size_bytes": len(content)},
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "private, no-store"
    doc, form = response.json()["sick_leave"], response.json()["upload"]
    case.files.append(doc["file_id"])
    uploaded = await case.client.post(
        form["url"], data=form["fields"], files={"file": ("test", content, media_type)}
    )
    assert uploaded.status_code in {200, 201, 204}, uploaded.text
    return doc


@pytest.mark.parametrize(
    "media_type,content",
    [
        ("application/pdf", b"%PDF-1.7\ntest"),
        ("image/png", b"\x89PNG\r\n\x1a\ntest"),
        ("image/jpeg", b"\xff\xd8\xfftest"),
    ],
)
async def test_upload_link_notify_and_staff_access(acceptance, media_type, content):
    """Пройти загрузку, привязку, журнал, доставку и чтение ролями без повторных событий."""
    case = acceptance
    assert (await case.client.get("/api/v1/sick-leaves")).status_code == 401
    assert (
        await case.client.get("/api/v1/sick-leaves", headers={"Authorization": "Bearer unknown"})
    ).status_code == 401
    doc = await _upload(case, media_type, content)
    path = f"/api/v1/sick-leaves/{doc['id']}"
    absences = await case.client.get(path + "/absences", headers=_headers())
    assert absences.status_code == 200, absences.text
    assert absences.headers["cache-control"] == "private, no-store"
    expected = {str(lesson.id) for lesson in case.journal.lessons[:3]}
    assert {item["lesson_id"] for item in absences.json()["items"]} == expected
    submitted = await case.client.post(path + "/submit", headers=_headers(), json={"consent": True})
    assert submitted.status_code == 200 and submitted.json()["status"] == "submitted"
    assert submitted.headers["cache-control"] == "private, no-store"
    async with case.sessions() as session:
        links = await session.scalars(
            select(SickLeaveLesson.lesson_id).where(SickLeaveLesson.sick_leave_id == UUID(doc["id"]))
        )
        assert {str(identifier) for identifier in links} == expected
        marks = [await session.get(Attendance, mark.id) for mark in case.journal.marks]
        assert all(not mark.absence_valid for mark in marks)
    respectful = (
        f"/api/v1/journal/offerings/{case.journal.offering}/attendance/{case.journal.marks[0].id}/respectful"
    )
    assert (
        await case.client.post(respectful, headers=_headers(), json={"sick_leave_id": doc["id"]})
    ).status_code == 403
    confirmed = await case.client.post(
        respectful, headers=_headers("teacher"), json={"sick_leave_id": doc["id"]}
    )
    assert confirmed.status_code == 200 and confirmed.json()["changed"] is True
    source = FileSickLeaveDirectory(str(case.directory.path))
    assert await prepare_one(case.sessions, source)

    async def write_log(event):
        with case.log.open("ab") as stream:
            stream.write(cloud_event(event) + b"\n")

    for _ in range(10):
        if not await relay_one(case.sessions, write_log):
            break
    else:
        pytest.fail("Очередь отдельной тестовой базы не опустела")
    delivered = [json.loads(line) for line in case.log.read_text(encoding="utf-8").splitlines()]
    messages = [event for event in delivered if event["type"] == NOTIFICATION_REQUESTED]
    assert len(messages) == 3
    assert {event["data"]["recipient_id"] for event in messages} == {
        str(case.identities[role]) for role in ("curator", "deanery", "teacher")
    }
    assert all(
        set(event["data"]) == {"kind", "sick_leave_id", "recipient_id", "student_id", "from", "to"}
        for event in messages
    )
    assert all(event["data"]["sick_leave_id"] == doc["id"] for event in messages)
    assert sum(event["type"] == SICK_LEAVE_SUBMITTED for event in delivered) == 1
    assert PAYLOAD["note"] not in case.log.read_text(encoding="utf-8")
    assert "sick-leaves/" not in case.log.read_text(encoding="utf-8")
    replay = await case.client.post(path + "/submit", headers=_headers(), json={"consent": True})
    assert replay.status_code == 200
    assert not await prepare_one(case.sessions, source)
    assert not await relay_one(case.sessions, write_log)
    assert len(case.log.read_text(encoding="utf-8").splitlines()) == len(delivered)
    for role in ("student", "curator", "deanery"):
        suffix = "" if role == "student" else "?scope=group"
        downloaded = await case.client.get(path + "/file" + suffix, headers=_headers(role))
        assert downloaded.status_code == 200 and downloaded.content == content
        assert downloaded.headers["content-type"] == media_type
        assert downloaded.headers["cache-control"] == "private, no-store"
    teacher = await case.client.get(path + "?scope=group", headers=_headers("teacher"))
    assert teacher.status_code == 200 and set(teacher.json()) == {"id", "from", "to", "status", "lesson_ids"}
    assert teacher.headers["cache-control"] == "private, no-store"
    assert set(teacher.json()["lesson_ids"]) == expected
    for role, suffix in (("teacher", "?scope=group"), ("outsider", "?scope=group"), ("other", "")):
        assert (await case.client.get(path + "/file" + suffix, headers=_headers(role))).status_code == 403
    for suffix in ("", "/file"):
        assert (
            await case.client.get(path + suffix + "?scope=group", headers=_headers("outsider"))
        ).status_code == 403
    async with case.sessions() as session:
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == doc["id"])))
        assert len(events) == 4 and all(event.published_at is not None for event in events)
        audits = list(
            await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == UUID(doc["id"])))
        )
        assert sum(audit.action == "submitted" for audit in audits) == 1
        assert {audit.actor_id for audit in audits if audit.action == "downloaded"} == {
            case.identities[role] for role in ("student", "curator", "deanery")
        }
        assert len([audit for audit in audits if audit.action == "downloaded"]) == 3


@pytest.mark.parametrize(
    "consent,expected_status", [({}, 403), ({"consent": False}, 403), ({"consent": None}, 400)]
)
async def test_no_consent_has_no_submission_links_or_notifications(acceptance, consent, expected_status):
    """Отклонить создание и отправку без согласия, не меняя журнал и очередь."""
    case = acceptance
    payload = {key: value for key, value in PAYLOAD.items() if key != "consent"} | consent
    rejected = await case.client.post("/api/v1/sick-leaves", headers=_headers(), json=payload)
    assert rejected.status_code == expected_status
    assert rejected.headers["content-type"] == "application/problem+json"
    assert (await case.client.get("/api/v1/sick-leaves", headers=_headers())).json()["items"] == []
    doc = await _upload(case)
    path = f"/api/v1/sick-leaves/{doc['id']}"
    rejected = await case.client.post(path + "/submit", headers=_headers(), json=consent)
    assert rejected.status_code == expected_status, rejected.text
    assert (await case.client.get(path + "/file", headers=_headers())).status_code == 409
    async with case.sessions() as session:
        stored = await session.get(SickLeave, UUID(doc["id"]))
        assert stored.status == "draft"
        assert await session.get(SickLeaveNotificationBatch, stored.id) is None
        assert not list(
            await session.scalars(select(SickLeaveLesson).where(SickLeaveLesson.sick_leave_id == stored.id))
        )
        assert not list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == doc["id"])))
        assert [
            audit.action
            for audit in await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == stored.id))
        ] == ["created"]
        marks = [await session.get(Attendance, mark.id) for mark in case.journal.marks]
        assert all(not mark.absence_valid for mark in marks)
    source = FileSickLeaveDirectory(str(case.directory.path))
    assert not await prepare_one(case.sessions, source)
