"""Проверки собственных документов и вложений через HTTP и настоящую PostgreSQL."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_teacher_docs_storage_postgres import docs_dsn as docs_dsn

from app.core.access_deps import get_access_client
from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.integrations.access import AccessClient
from app.integrations.teacher_doc_files import S3TeacherDocFiles, get_teacher_doc_files
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.teacher_docs import DocApprovalTask, DocAttachment, DocItem, DocRouteStep, DocSedRegistration
from app.schemas.teacher_docs import UploadForm
from app.services.teacher_docs import TeacherDocsService

pytestmark = pytest.mark.integration
ROOT = "/api/v1/teacher-docs"
DOC = {"type": "outgoing", "title": "Документ преподавателя"}
FILE = {"filename": "Документ.pdf", "media_type": "application/pdf", "size_bytes": 12}


class TestFiles:
    """Управляемый заменитель файлов для независимых проверок прав и транзакций."""

    __test__ = False

    def __init__(self):
        self.uploaded, self.sealed = set(), []

    async def upload_form(self, file_id, media_type, size):
        """Вернуть форму без сетевого обращения."""
        return UploadForm(url="https://files.invalid", fields={"key": str(file_id)})

    async def seal(self, file_id, media_type, size):
        """Проверить наличие тестовой загрузки."""
        if file_id not in self.uploaded:
            raise ApiError(409, "doc_file_missing", "Файл ещё не загружен")
        self.sealed.append(file_id)

    async def download(self, file_id, media_type, size):
        """Вернуть тестовый файл."""
        return b"%PDF-1.7test!"


@pytest.fixture
async def api(docs_dsn, monkeypatch):
    """Изолировать HTTP-пользователя, общие зависимости и собственные записи БД."""
    engine = create_async_engine(docs_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor, other = uuid4(), uuid4()
    user = User(str(actor), "teacher", ("teacher",))
    files = TestFiles()
    provider = AsyncMock(has_access=AsyncMock(return_value=True))

    async def session_dep():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_lks_session, session_dep)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: AccessClient(provider))
    monkeypatch.setitem(app.dependency_overrides, get_teacher_doc_files, lambda: files)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                client=client, sessions=sessions, actor=actor, other=other, files=files, provider=provider
            )
    finally:
        async with sessions() as session, session.begin():
            ids = list(
                await session.scalars(select(DocItem.id).where(DocItem.owner_teacher_id.in_([actor, other])))
            )
            await session.execute(delete(DocAttachment).where(DocAttachment.doc_id.in_(ids)))
            await session.execute(delete(DocSedRegistration).where(DocSedRegistration.doc_id.in_(ids)))
            await session.execute(delete(DocApprovalTask).where(DocApprovalTask.doc_id.in_(ids)))
            await session.execute(delete(DocRouteStep).where(DocRouteStep.doc_id.in_(ids)))
            await session.execute(delete(DocItem).where(DocItem.id.in_(ids)))
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(ids)))
            await session.execute(
                delete(OutboxEvent).where(OutboxEvent.subject.in_([str(uid) for uid in ids]))
            )
        await engine.dispose()


async def _create(api):
    response = await api.client.post(ROOT, json=DOC)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()


async def _file(api, doc):
    response = await api.client.post(f"{ROOT}/{doc['id']}/attachments", json=FILE)
    assert response.status_code == 201, response.text
    return response.json()


async def test_create_patch_pagination_and_archive(api):
    """Пройти CRUD полей и пагинацию, отделив чужие документы и архивный фильтр."""
    docs = [await _create(api) for _ in range(3)]
    assert docs[0]["owner_teacher_id"] == str(api.actor) and docs[0]["status"] == "draft"
    async with api.sessions() as session, session.begin():
        session.add(DocItem(owner_teacher_id=api.other, **DOC))
        own = await session.get(DocItem, UUID(docs[0]["id"]))
        own.status = "archived"
    first = (await api.client.get(ROOT, params={"limit": 2})).json()
    second = (await api.client.get(ROOT, params={"limit": 2, "cursor": first["next_cursor"]})).json()
    assert {row["id"] for row in first["items"] + second["items"]} == {row["id"] for row in docs}
    assert second["next_cursor"] is None
    archive = (await api.client.get(ROOT, params={"status": "archived"})).json()
    assert [row["id"] for row in archive["items"]] == [docs[0]["id"]]
    response = await api.client.patch(f"{ROOT}/{docs[1]['id']}", json={"title": "  Изменено  "})
    assert response.status_code == 200 and response.json()["title"] == "Изменено"
    assert response.json()["type"] == DOC["type"]


@pytest.mark.parametrize(
    "body",
    [
        {"owner_teacher_id": str(uuid4())},
        {"status": "approved"},
        {"title": " "},
        {"title": None},
        {"type": "\x00"},
        {},
    ],
)
async def test_invalid_patch_never_changes_owner_or_state(api, body):
    """Отклонить подмену защищённых полей, пустые значения и пустой PATCH."""
    doc = await _create(api)
    response = await api.client.patch(f"{ROOT}/{doc['id']}", json=body)
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"
    assert (await api.client.get(f"{ROOT}/{doc['id']}")).json() == doc


async def test_patch_requires_read_permission_for_full_card_response(api):
    """Не выдавать карточку или менять строку при отсутствии права прочитать ответ."""
    doc = await _create(api)
    await _file(api, doc)
    api.provider.has_access.side_effect = lambda user, resource, ident, action: action != "doc_read"
    response = await api.client.patch(f"{ROOT}/{doc['id']}", json={"title": "Новое"})
    assert response.status_code == 403 and response.headers["cache-control"] == "private, no-store"
    async with api.sessions() as session:
        stored = await session.get(DocItem, UUID(doc["id"]))
        assert stored.title == DOC["title"]


async def test_foreign_request_does_not_wait_for_owner_document_lock(api, monkeypatch):
    """Отклонить чужой запрос без ожидания завершения изменения владельца."""
    doc = await _create(api)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(api.other), "other", ("teacher",))
    )
    path = f"{ROOT}/{doc['id']}"
    async with api.sessions() as session, session.begin():
        await session.execute(select(DocItem).where(DocItem.id == UUID(doc["id"])).with_for_update())
        response = await asyncio.wait_for(api.client.patch(path, json={"title": "Чужое"}), timeout=3)
        assert response.status_code == 403
        response = await asyncio.wait_for(api.client.get(path), timeout=3)
        assert response.status_code == 403


@pytest.mark.parametrize("role", ["student", "methodist", "admin", "curator", "assistant"])
async def test_unrelated_roles_cannot_create_or_read(api, monkeypatch, role):
    """Не предоставлять личные операции по дополнительным ролям."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(api.actor), role, (role,))
    )
    assert (await api.client.post(ROOT, json=DOC)).status_code == 403
    assert (await api.client.get(ROOT)).status_code == 403


async def test_foreign_document_and_attachment_are_forbidden(api, monkeypatch):
    """Не выдавать чужую карточку, форму, файл или возможность изменения."""
    doc = await _create(api)
    item = (await _file(api, doc))["attachment"]
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: User(str(api.other), "other", ("teacher", "admin")),
    )
    path = f"{ROOT}/{doc['id']}"
    calls = [
        ("get", path, None),
        ("patch", path, {"title": "Чужой"}),
        ("post", path + "/attachments", FILE),
        ("post", path + f"/attachments/{item['id']}/complete", None),
        ("get", path + f"/attachments/{item['id']}/file", None),
        ("delete", path + f"/attachments/{item['id']}", None),
    ]
    for method, url, payload in calls:
        response = await api.client.request(method, url, **({"json": payload} if payload else {}))
        assert response.status_code == 403, response.text
    assert (await api.client.get(ROOT)).json()["items"] == []
    assert (await api.client.get(f"{ROOT}/{uuid4()}")).status_code == 404


@pytest.mark.parametrize("status", ["in_review", "approved", "rejected", "archived"])
async def test_non_draft_cannot_change_fields_or_attachments(api, status):
    """Сохранить содержимое документа после выхода из черновика."""
    doc = await _create(api)
    item = (await _file(api, doc))["attachment"]
    async with api.sessions() as session, session.begin():
        stored = await session.get(DocItem, UUID(doc["id"]))
        stored.status = status
    path = f"{ROOT}/{doc['id']}"
    assert (await api.client.patch(path, json={"title": "Новое"})).status_code == 409
    assert (await api.client.post(path + "/attachments", json=FILE)).status_code == 409
    assert (await api.client.post(path + f"/attachments/{item['id']}/complete")).status_code == 409
    assert (await api.client.delete(path + f"/attachments/{item['id']}")).status_code == 409
    assert (await api.client.get(path)).status_code == 200


async def test_attachment_confirmation_is_atomic_and_replay_safe(api):
    """Подтвердить файл один раз при конкурентных запросах, скачать и удалить связь."""
    doc = await _create(api)
    item = (await _file(api, doc))["attachment"]
    path = f"{ROOT}/{doc['id']}/attachments/{item['id']}"
    assert (await api.client.get(path + "/file")).status_code == 409
    assert (await api.client.post(path + "/complete")).status_code == 409
    api.files.uploaded.add(UUID(item["id"]))
    responses = await asyncio.gather(*[api.client.post(path + "/complete") for _ in range(3)])
    assert all(response.status_code == 200 and response.json()["ready"] for response in responses)
    assert len(api.files.sealed) == 1
    downloaded = await api.client.get(path + "/file")
    assert downloaded.status_code == 200 and downloaded.content == b"%PDF-1.7test!"
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    async with api.sessions() as session:
        audits = list(
            await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == UUID(doc["id"])))
        )
        assert [row.action for row in audits].count("attachment_confirmed") == 1
        assert [row.action for row in audits].count("downloaded") == 1
        assert all("title" not in str(row.after) and "filename" not in str(row.after) for row in audits)
    assert (await api.client.delete(path)).status_code == 204
    assert (await api.client.get(path + "/file")).status_code == 404


async def test_removal_waits_for_download_and_audit(api, monkeypatch):
    """Сериализовать выдачу подтверждённого файла и удаление его связи."""
    doc = await _create(api)
    item = (await _file(api, doc))["attachment"]
    api.files.uploaded.add(UUID(item["id"]))
    path = f"{ROOT}/{doc['id']}/attachments/{item['id']}"
    assert (await api.client.post(path + "/complete")).status_code == 200
    entered, finish = asyncio.Event(), asyncio.Event()
    original_download = api.files.download

    async def blocked_download(*args):
        entered.set()
        await finish.wait()
        return await original_download(*args)

    monkeypatch.setattr(api.files, "download", blocked_download)
    downloading = asyncio.create_task(api.client.get(path + "/file"))
    removal = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        removal = asyncio.create_task(api.client.delete(path))
        # Удаление должно ждать блокировку документа, пока выдача не зафиксирует аудит.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(removal), timeout=0.25)
    finally:
        finish.set()
        downloaded = await asyncio.wait_for(downloading, timeout=5)
        if removal is not None:
            removed = await asyncio.wait_for(removal, timeout=5)
    assert downloaded.status_code == 200 and removed.status_code == 204
    assert (await api.client.get(path + "/file")).status_code == 404


@pytest.mark.parametrize("action", ["doc_create", "doc_read", "doc_write", "doc_download"])
async def test_resource_grants_are_required_and_revocation_ignores_cache(api, monkeypatch, action):
    """Требовать явный grant и не использовать ранее разрешающий ответ Redis."""
    doc = await _create(api)
    file = (await _file(api, doc))["attachment"]
    api.files.uploaded.add(UUID(file["id"]))
    path = f"{ROOT}/{doc['id']}"
    assert (await api.client.post(path + f"/attachments/{file['id']}/complete")).status_code == 200
    redis = AsyncMock(get=AsyncMock(return_value=b"true"))
    access = AccessClient(api.provider, redis)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    api.provider.has_access.side_effect = lambda user, resource, ident, requested: requested != action
    if action == "doc_create":
        response = await api.client.post(ROOT, json=DOC)
    elif action == "doc_write":
        response = await api.client.patch(path, json={"title": "Новое"})
    else:
        response = await api.client.get(path + f"/attachments/{file['id']}/file")
    assert response.status_code == 403
    redis.get.assert_not_awaited()


async def test_storage_and_outbox_failures_do_not_commit_partial_state(api, monkeypatch):
    """Откатить создание при отказе outbox и сохранить pending при отказе хранилища."""
    doc = await _create(api)
    file = (await _file(api, doc))["attachment"]
    monkeypatch.setattr(
        api.files, "seal", AsyncMock(side_effect=ApiError(503, "doc_files_unavailable", "Отказ"))
    )
    path = f"{ROOT}/{doc['id']}/attachments/{file['id']}"
    assert (await api.client.post(path + "/complete")).status_code == 503
    assert not (await api.client.get(f"{ROOT}/{doc['id']}")).json()["attachments"][0]["ready"]
    monkeypatch.setattr(
        "app.services.teacher_docs.publish", AsyncMock(side_effect=RuntimeError("outbox failed"))
    )
    response = await api.client.post(ROOT, json=DOC)
    assert response.status_code == 500
    async with api.sessions() as session:
        assert (
            len(list(await session.scalars(select(DocItem).where(DocItem.owner_teacher_id == api.actor))))
            == 1
        )


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"size_bytes": 0}, 400),
        ({"size_bytes": True}, 400),
        ({"size_bytes": 20 * 1024 * 1024 + 1}, 413),
        ({"filename": "../file"}, 400),
        ({"media_type": "text/plain\r\nX-Test: value"}, 400),
    ],
)
async def test_invalid_attachment_is_rejected(api, changes, expected):
    """Отклонить неверные размеры, опасные имена и подмену HTTP-заголовков."""
    doc = await _create(api)
    assert (
        await api.client.post(f"{ROOT}/{doc['id']}/attachments", json=FILE | changes)
    ).status_code == expected
    assert (await api.client.get(f"{ROOT}/{doc['id']}")).json()["attachments"] == []


async def test_missing_authentication_is_rejected(api, monkeypatch):
    """Проверить штатную общую зависимость аутентификации."""
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    assert (await api.client.get(ROOT)).status_code == 401


async def test_audit_failure_never_returns_file(api, monkeypatch):
    """Не выдавать байты, если аудит скачивания не удалось сохранить."""
    doc = await _create(api)
    file = (await _file(api, doc))["attachment"]
    api.files.uploaded.add(UUID(file["id"]))
    path = f"{ROOT}/{doc['id']}/attachments/{file['id']}"
    assert (await api.client.post(path + "/complete")).status_code == 200

    def fail_audit(*args):
        raise ApiError(503, "audit_unavailable", "Аудит недоступен")

    monkeypatch.setattr(TeacherDocsService, "_audit", fail_audit)
    response = await api.client.get(path + "/file")
    assert response.status_code == 503 and response.content != b"%PDF-1.7test!"
    async with api.sessions() as session:
        assert not list(
            await session.scalars(
                select(AuditRecord).where(
                    AuditRecord.entity_id == UUID(doc["id"]), AuditRecord.action == "downloaded"
                )
            )
        )


async def test_attachment_id_cannot_be_substituted_between_documents(api):
    """Проверить связь вложения с документом, даже когда оба документа принадлежат владельцу."""
    first, second = await _create(api), await _create(api)
    file = (await _file(api, first))["attachment"]
    path = f"{ROOT}/{second['id']}/attachments/{file['id']}"
    assert (await api.client.post(path + "/complete")).status_code == 403
    assert (await api.client.get(path + "/file")).status_code == 403
    assert (await api.client.delete(path)).status_code == 403


@pytest.mark.parametrize("changes", [{"owner_teacher_id": str(uuid4())}, {"status": "approved"}])
async def test_create_does_not_accept_protected_fields(api, changes):
    """Не позволять задать владельца и состояние нового документа через HTTP."""
    assert (await api.client.post(ROOT, json=DOC | changes)).status_code == 400
    assert (await api.client.get(ROOT)).json()["items"] == []


@pytest.mark.parametrize(
    "media_type,content",
    [
        ("application/pdf", b"%PDF-1.7test!"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK\x03\x04document"),
    ],
)
async def test_real_s3_upload_confirm_and_download(api, monkeypatch, media_type, content):
    """Загрузить настоящие байты по подписанной форме, подтвердить и скачать защищённую копию."""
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
            pytest.fail("Не настроено тестовое S3")
        pytest.skip("Нужно отдельное S3 для загрузки вложений")
    assert values["bucket"].endswith("-test")
    for name, value in values.items():
        monkeypatch.setattr(
            settings, f"teacher_docs_s3_{name}", SecretStr(value) if name.endswith("key") else value
        )
    adapter = S3TeacherDocFiles()
    monkeypatch.setitem(app.dependency_overrides, get_teacher_doc_files, lambda: adapter)
    doc = await _create(api)
    response = await api.client.post(
        f"{ROOT}/{doc['id']}/attachments", json=FILE | {"media_type": media_type, "size_bytes": len(content)}
    )
    assert response.status_code == 201, response.text
    result = response.json()
    item, form = result["attachment"], result["upload"]
    path = f"{ROOT}/{doc['id']}/attachments/{item['id']}"
    client = adapter._client()
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10) as uploader:
            for fields, body in [
                (form["fields"], content + b"x"),
                (form["fields"] | {"key": f"teacher-docs/attachments/{item['id']}"}, content),
            ]:
                rejected = await uploader.post(
                    form["url"], data=fields, files={"file": ("test", body, media_type)}
                )
                assert rejected.status_code in {400, 403}
            uploaded = await uploader.post(
                form["url"], data=form["fields"], files={"file": ("test", content, media_type)}
            )
            assert uploaded.status_code in {200, 201, 204}, uploaded.text
            assert (await api.client.post(path + "/complete")).status_code == 200
            replaced = await uploader.post(
                form["url"], data=form["fields"], files={"file": ("test", b"x" * len(content), media_type)}
            )
            assert replaced.status_code in {200, 201, 204}
            assert (await api.client.post(path + "/complete")).status_code == 200
            downloaded = await api.client.get(path + "/file")
            assert downloaded.status_code == 200 and downloaded.content == content
            assert "attachment" in downloaded.headers["content-disposition"]
    finally:
        for folder in ("uploads", "attachments"):
            client.delete_object(Bucket=values["bucket"], Key=f"teacher-docs/{folder}/{item['id']}")
        client.close()
