"""Полная приёмка документооборота через HTTP/TCP, PostgreSQL, S3 и stub СЭД."""

import asyncio
import os
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from test_doc_workflow_e2e import acceptance as acceptance
from test_teacher_docs_api_postgres import DOC, ROOT
from test_teacher_docs_api_postgres import api as api
from test_teacher_docs_api_postgres import docs_dsn as docs_dsn

from app.core.config import settings
from app.integrations.teacher_doc_files import S3TeacherDocFiles, get_teacher_doc_files
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.teacher_docs import DocApprovalTask, DocSedRegistration

pytestmark = [pytest.mark.integration, pytest.mark.e2e]
CONTENT = b"%PDF-1.7test!"


def _headers(acceptance, index=0):
    return {"Authorization": f"Bearer {acceptance.tokens[index]}"}


@pytest.fixture
async def full_api(acceptance, monkeypatch):
    """Подключить настоящее S3 к уже открытому HTTP-серверу и очищать только свои объекты."""
    values = {
        name: os.getenv(f"LKS_T21_S3_TEST_{suffix}", "")
        for name, suffix in {
            "bucket": "BUCKET",
            "endpoint_url": "ENDPOINT",
            "access_key": "ACCESS_KEY",
            "secret_key": "SECRET_KEY",
        }.items()
    }
    if not all(values.values()):
        if os.getenv("LKS_RUN_INTEGRATION") == "1":
            pytest.fail("Не настроено обязательное S3 приёмки документов")
        pytest.skip("Нужно выделенное S3 в LKS_T21_S3_TEST_*")
    assert values["bucket"].endswith("-test"), "Разрешён только тестовый bucket"
    for name, value in values.items():
        monkeypatch.setattr(
            settings, f"teacher_docs_s3_{name}", SecretStr(value) if name.endswith("key") else value
        )
    adapter = S3TeacherDocFiles()
    monkeypatch.setitem(app.dependency_overrides, get_teacher_doc_files, lambda: adapter)
    acceptance.files = []
    try:
        yield acceptance
    finally:
        storage = adapter._client()
        try:
            for file_id in acceptance.files:
                for folder in ("uploads", "attachments"):
                    await asyncio.to_thread(
                        storage.delete_object, Bucket=values["bucket"], Key=f"teacher-docs/{folder}/{file_id}"
                    )
        finally:
            storage.close()


async def _create(full_api):
    response = await full_api.client.post(ROOT, json=DOC, headers=_headers(full_api))
    assert response.status_code == 201, response.text
    doc = response.json()
    assert doc["owner_teacher_id"] == str(full_api.actors[0]) and doc["status"] == "draft"
    full_api.configure(doc["id"])
    return doc


async def _upload(full_api, doc):
    path = f"{ROOT}/{doc['id']}/attachments"
    metadata = {"filename": "Приёмка.pdf", "media_type": "application/pdf", "size_bytes": len(CONTENT)}
    response = await full_api.client.post(path, json=metadata, headers=_headers(full_api))
    assert response.status_code == 201, response.text
    item, form = response.json()["attachment"], response.json()["upload"]
    full_api.files.append(item["id"])
    assert (
        await full_api.client.post(f"{path}/{item['id']}/complete", headers=_headers(full_api))
    ).status_code == 409
    async with httpx.AsyncClient(trust_env=False, timeout=10) as uploader:
        uploaded = await uploader.post(
            form["url"],
            data=form["fields"],
            files={"file": (metadata["filename"], CONTENT, metadata["media_type"])},
        )
    assert uploaded.status_code in {200, 201, 204}, uploaded.text
    complete = await full_api.client.post(f"{path}/{item['id']}/complete", headers=_headers(full_api))
    assert complete.status_code == 200 and complete.json()["ready"]
    return item, form


async def _route(full_api, doc, count, reject=False):
    body = {"steps": [{"assignee_user_id": str(actor)} for actor in full_api.actors[1 : count + 1]]}
    response = await full_api.client.post(f"{ROOT}/{doc['id']}/route", json=body, headers=_headers(full_api))
    assert response.status_code == 200, response.text
    task = response.json()["steps"][0]["task"]["id"]
    assert [step["task"] is not None for step in response.json()["steps"]] == [True] + [False] * (count - 1)
    for step in range(1, count + 1):
        inbox = await full_api.client.get(
            f"{ROOT}/tasks", params={"status": "pending"}, headers=_headers(full_api, step)
        )
        assert inbox.status_code == 200 and [row["id"] for row in inbox.json()["items"]] == [task]
        action = "reject" if reject and step == 2 else "approve"
        response = await full_api.client.post(
            f"{ROOT}/tasks/{task}/{action}", headers=_headers(full_api, step)
        )
        assert response.status_code == 200, response.text
        task = response.json()["next_task_id"]
        if action == "reject":
            break
    assert task is None and response.json()["status"] == ("rejected" if reject else "approved")


@pytest.mark.parametrize("count,reject", [(2, False), (3, False), (3, True)])
async def test_create_file_route_sed_archive_and_preserved_access(full_api, monkeypatch, count, reject):
    """Пройти полный путь документа и файла, проверить отказы и сохранность после архива."""
    client = full_api.client
    assert (await client.post(ROOT, json=DOC)).status_code == 401
    doc = await _create(full_api)
    path = f"{ROOT}/{doc['id']}"
    assert (await client.post(path + "/archive")).status_code == 401
    assert (await client.post(path + "/archive", headers=_headers(full_api))).status_code == 409
    item, form = await _upload(full_api, doc)
    file_path = f"{path}/attachments/{item['id']}/file"
    assert (await client.get(file_path, headers=_headers(full_api))).content == CONTENT
    await _route(full_api, doc, count, reject)
    for suffix in ("", "/route", "/sed", f"/attachments/{item['id']}/file"):
        assert (await client.get(path + suffix, headers=_headers(full_api, 1))).status_code == 403
    assert (await client.post(path + "/archive", headers=_headers(full_api, 1))).status_code == 403
    receipt = await client.post(path + "/sed/register", headers=_headers(full_api))
    assert receipt.status_code == (409 if reject else 200), receipt.text
    if not reject:
        assert receipt.json()["provider"] == "stub" and receipt.json()["status"] == "registered"
        monkeypatch.setattr(settings, "sed_provider", "real")
        assert (await client.get(path + "/sed", headers=_headers(full_api))).status_code == 501
    full_api.configure(doc["id"], omit_owner_actions=("doc_archive",))
    assert (await client.post(path + "/archive", headers=_headers(full_api))).status_code == 403
    full_api.configure(doc["id"])
    archived = await asyncio.gather(
        *[client.post(path + "/archive", headers=_headers(full_api)) for _ in range(3)]
    )
    assert all(
        response.status_code == 200 and response.json()["status"] == "archived" for response in archived
    )
    assert all(response.json() == {"id": doc["id"], "status": "archived"} for response in archived)
    assert (await client.post(path + "/archive", headers=_headers(full_api))).status_code == 200
    card = (await client.get(path, headers=_headers(full_api))).json()
    assert card["status"] == "archived" and card["attachments"][0]["id"] == item["id"]
    archive = (await client.get(ROOT, params={"status": "archived"}, headers=_headers(full_api))).json()
    assert [row["id"] for row in archive["items"]] == [doc["id"]]
    assert (
        await client.patch(path, json={"title": "Позднее изменение"}, headers=_headers(full_api))
    ).status_code == 409
    assert (
        await client.delete(f"{path}/attachments/{item['id']}", headers=_headers(full_api))
    ).status_code == 409
    assert (await client.post(path + "/sed/register", headers=_headers(full_api))).status_code == 409
    monkeypatch.setattr(settings, "sed_provider", "stub")
    sed = await client.get(path + "/sed", headers=_headers(full_api))
    assert sed.status_code == (404 if reject else 200)
    if not reject:
        assert sed.json() == receipt.json()
    async with httpx.AsyncClient(trust_env=False, timeout=10) as uploader:
        replaced = await uploader.post(
            form["url"],
            data=form["fields"],
            files={"file": ("replacement.pdf", b"x" * len(CONTENT), "application/pdf")},
        )
    assert replaced.status_code in {200, 201, 204}, replaced.text
    full_api.configure(doc["id"], omit_owner_actions=("doc_download",))
    assert (await client.get(file_path, headers=_headers(full_api))).status_code == 403
    full_api.configure(doc["id"])
    downloaded = await client.get(file_path, headers=_headers(full_api))
    assert downloaded.status_code == 200 and downloaded.content == CONTENT
    assert downloaded.headers["cache-control"] == "private, no-store"
    async with full_api.sessions() as session:
        doc_id = UUID(doc["id"])
        tasks = list(await session.scalars(select(DocApprovalTask).where(DocApprovalTask.doc_id == doc_id)))
        assert len(tasks) == (2 if reject else count) and all(task.status != "pending" for task in tasks)
        audits = list(await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == doc_id)))
        assert sum(audit.action == "archived" for audit in audits) == 1
        assert all("title" not in str(audit.after) and "filename" not in str(audit.after) for audit in audits)
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(doc_id))))
        assert sum(event.data.get("action") == "archived" for event in events) == 1
        assert all("title" not in str(event.data) and "filename" not in str(event.data) for event in events)
        registration = await session.get(DocSedRegistration, (doc_id, "stub"))
        assert (registration is None) == reject


async def test_archive_list_filters_before_cursor_pagination(full_api):
    """Получить архив страницами без черновиков, потерь и повторов документов."""
    expected = set()
    for _ in range(3):
        doc = await _create(full_api)
        await _route(full_api, doc, 2)
        assert (
            await full_api.client.post(f"{ROOT}/{doc['id']}/archive", headers=_headers(full_api))
        ).status_code == 200
        expected.add(doc["id"])
    await _create(full_api)
    found, cursor = [], None
    for _ in range(4):
        params = {"status": "archived", "limit": 1}
        if cursor:
            params["cursor"] = cursor
        response = await full_api.client.get(ROOT, params=params, headers=_headers(full_api))
        assert response.status_code == 200, response.text
        page = response.json()
        found.extend(row["id"] for row in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(found) == 3 and set(found) == expected and found == sorted(found) and cursor is None
