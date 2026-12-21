"""Проверки постоянной stub-регистрации СЭД, прав, флага и аудита через API."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from test_teacher_docs_api_postgres import DOC, ROOT
from test_teacher_docs_api_postgres import api as api
from test_teacher_docs_api_postgres import docs_dsn as docs_dsn

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.sed import StubSedProvider, get_sed_provider
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.teacher_docs import DocAttachment, DocItem, DocSedRegistration
from app.schemas.doc_sed import DocSedResult
from app.services.doc_sed import DocSedService

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def stub_mode(monkeypatch):
    """Явно изолировать выбор провайдера от пользовательской конфигурации."""
    monkeypatch.setattr(settings, "sed_provider", "stub")


async def _document(api, status="approved", attachment=False):
    response = await api.client.post(ROOT, json=DOC)
    assert response.status_code == 201, response.text
    doc = response.json()
    async with api.sessions() as session, session.begin():
        stored = await session.get(DocItem, UUID(doc["id"]))
        stored.status = status
        if attachment:
            session.add(
                DocAttachment(
                    id=uuid4(),
                    doc_id=stored.id,
                    filename="Документ.pdf",
                    media_type="application/pdf",
                    size_bytes=12,
                    ready=True,
                )
            )
    return doc


async def _records(api, doc):
    async with api.sessions() as session:
        doc_id = UUID(doc["id"])
        stored = await session.get(DocItem, doc_id)
        registrations = list(
            await session.scalars(select(DocSedRegistration).where(DocSedRegistration.doc_id == doc_id))
        )
        audits = list(
            await session.scalars(
                select(AuditRecord).where(AuditRecord.entity_id == doc_id, AuditRecord.action.like("sed_%"))
            )
        )
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(doc_id))))
        return stored.status, registrations, audits, events


async def test_stub_register_read_and_repeat_persist_across_sessions(api):
    """Пройти круг регистрации и чтения без потери данных при создании нового клиента."""
    doc = await _document(api, attachment=True)
    path = f"{ROOT}/{doc['id']}/sed"
    created = await api.client.post(
        path + "/register", json={"title": "Подмена", "owner_teacher_id": str(api.other)}
    )
    assert created.status_code == 200, created.text
    receipt = created.json()
    assert receipt["provider"] == "stub" and receipt["status"] == "registered"
    assert receipt["external_id"].startswith("stub-") and receipt["doc_id"] == doc["id"]
    assert created.headers["cache-control"] == "private, no-store"
    read = await api.client.get(path)
    repeated = await api.client.post(path + "/register")
    assert read.status_code == repeated.status_code == 200
    assert read.json() == repeated.json() == receipt
    async with api.sessions() as session:
        result = await StubSedProvider(session).status(UUID(doc["id"]))
        assert result.model_dump(mode="json") == receipt
    state = await _records(api, doc)
    assert state[0] == "approved" and len(state[1]) == 1 and len(state[2]) == 3
    assert len(state[3]) == 2
    payload = state[1][0].payload
    assert payload["title"] == DOC["title"] and payload["owner_teacher_id"] == str(api.actor)
    assert len(payload["attachments"]) == 1 and payload["attachments"][0]["filename"] == "Документ.pdf"
    assert not {"url", "upload", "content", "bytes"} & payload.keys()
    assert all("title" not in str(audit.after) and "filename" not in str(audit.after) for audit in state[2])
    assert all(audit.after["outcome"] == "success" for audit in state[2])


@pytest.mark.parametrize("status", ["completed", "rejected"])
async def test_sed_status_changes_do_not_change_document_approval(api, status):
    """Прочитать изменённый статус источника, сохранив согласование документа."""
    doc = await _document(api)
    path = f"{ROOT}/{doc['id']}/sed"
    first = (await api.client.post(path + "/register")).json()
    async with api.sessions() as session, session.begin():
        registration = await session.get(DocSedRegistration, (UUID(doc["id"]), "stub"))
        registration.status = status
    result = await api.client.get(path)
    assert result.status_code == 200 and result.json()["status"] == status
    assert result.json()["external_id"] == first["external_id"]
    repeated = await api.client.post(path + "/register")
    assert repeated.json() == result.json()
    state = await _records(api, doc)
    assert state[0] == "approved" and len(state[1]) == 1 and len(state[3]) == 2


async def test_parallel_registration_creates_one_link_and_one_event_but_audits_each_call(api):
    """Сериализовать конкурентные регистрации и сохранить аудит каждого обращения."""
    doc = await _document(api)
    responses = await asyncio.gather(*[api.client.post(f"{ROOT}/{doc['id']}/sed/register") for _ in range(3)])
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json() == responses[0].json() for response in responses)
    state = await _records(api, doc)
    assert len(state[1]) == 1 and len(state[2]) == 3 and len(state[3]) == 2


@pytest.mark.parametrize("operation", ["register", "status"])
async def test_real_flag_returns_501_and_audits_without_reading_stub(api, monkeypatch, operation):
    """Не подменять боевую интеграцию существующим успешным результатом stub."""
    doc = await _document(api)
    path = f"{ROOT}/{doc['id']}/sed"
    assert (await api.client.post(path + "/register")).status_code == 200
    monkeypatch.setattr(settings, "sed_provider", "real")
    result = await (api.client.post(path + "/register") if operation == "register" else api.client.get(path))
    assert result.status_code == 501 and result.json()["code"] == "sed_not_implemented"
    assert result.headers["content-type"] == "application/problem+json"
    assert result.headers["cache-control"] == "private, no-store"
    state = await _records(api, doc)
    assert len(state[1]) == 1 and state[1][0].provider == "stub" and len(state[3]) == 2
    errors = [audit for audit in state[2] if audit.after["outcome"] == "error"]
    assert len(errors) == 1 and errors[0].after == {
        "provider": "real",
        "outcome": "error",
        "code": "sed_not_implemented",
    }
    monkeypatch.setattr(settings, "sed_provider", "stub")
    assert (await api.client.get(path)).status_code == 200


async def test_missing_registration_is_audited_404(api):
    """Отличить отсутствие регистрации от отсутствия собственного документа."""
    doc = await _document(api, status="draft")
    response = await api.client.get(f"{ROOT}/{doc['id']}/sed")
    assert response.status_code == 404 and response.json()["code"] == "sed_registration_not_found"
    assert response.headers["cache-control"] == "private, no-store"
    state = await _records(api, doc)
    assert len(state[1]) == 0 and len(state[2]) == 1 and state[2][0].after["outcome"] == "error"
    assert (await api.client.get(f"{ROOT}/{uuid4()}/sed")).status_code == 404


@pytest.mark.parametrize("status", ["draft", "in_review", "rejected", "archived"])
async def test_only_approved_can_register_without_provider_call(api, monkeypatch, status):
    """Отклонить регистрацию до обращения к провайдеру в неподходящем состоянии."""
    doc = await _document(api, status=status)
    provider = AsyncMock(name="provider")
    provider.name = "stub"
    monkeypatch.setitem(app.dependency_overrides, get_sed_provider, lambda: provider)
    assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 409
    provider.register.assert_not_awaited()
    state = await _records(api, doc)
    assert not state[1] and not state[2]


@pytest.mark.parametrize("roles", [("teacher",), ("teacher", "admin"), ("methodist",), ("assistant",)])
async def test_foreign_and_unrelated_roles_never_reach_provider(api, monkeypatch, roles):
    """Не выдать регистрацию или статус чужого документа по дополнительной роли."""
    doc = await _document(api)
    provider = AsyncMock()
    provider.name = "stub"
    monkeypatch.setitem(app.dependency_overrides, get_sed_provider, lambda: provider)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(api.other), "other", roles)
    )
    assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 403
    assert (await api.client.get(f"{ROOT}/{doc['id']}/sed")).status_code == 403
    provider.register.assert_not_awaited()
    provider.status.assert_not_awaited()


async def test_permissions_are_fresh_separate_and_checked_on_repeat(api):
    """Проверять отдельное право регистрации и doc_read при каждом чтении и повторе."""
    doc = await _document(api)
    path = f"{ROOT}/{doc['id']}/sed"
    api.provider.has_access.return_value = False
    assert (await api.client.post(path + "/register")).status_code == 403
    api.provider.has_access.assert_awaited_with(str(api.actor), "teacher", str(api.actor), "doc_sed_register")
    api.provider.has_access.return_value = True
    assert (await api.client.post(path + "/register")).status_code == 200
    api.provider.has_access.return_value = False
    assert (await api.client.post(path + "/register")).status_code == 403
    assert (await api.client.get(path)).status_code == 403
    api.provider.has_access.assert_awaited_with(str(api.actor), "teacher", str(api.actor), "doc_read")
    state = await _records(api, doc)
    assert len(state[1]) == len(state[2]) == 1


@pytest.mark.parametrize("failure_at", ["audit", "event"])
async def test_failed_audit_or_event_rolls_back_registration_and_allows_retry(api, monkeypatch, failure_at):
    """Не выдавать успешную регистрацию при сбое аудита или события."""
    doc = await _document(api)

    def failed_audit(*args, **kwargs):
        raise ApiError(503, "audit_unavailable", "Аудит недоступен")

    async def failed_event(*args, **kwargs):
        raise ApiError(503, "events_unavailable", "Журнал событий недоступен")

    with monkeypatch.context() as context:
        if failure_at == "audit":
            context.setattr(DocSedService, "_audit", failed_audit)
        else:
            context.setattr("app.services.doc_sed.publish", failed_event)
        assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 503
    state = await _records(api, doc)
    assert not state[1] and not state[2] and len(state[3]) == 1
    assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 200


async def test_provider_partial_write_is_rolled_back_but_failure_call_is_audited(api, monkeypatch):
    """Откатить частичную запись провайдера отдельно от аудита его ошибки."""
    doc = await _document(api)
    original = StubSedProvider.register

    async def failing(provider, document):
        await original(provider, document)
        raise ApiError(503, "sed_unavailable", "СЭД недоступна")

    with monkeypatch.context() as context:
        context.setattr(StubSedProvider, "register", failing)
        assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 503
    state = await _records(api, doc)
    assert not state[1] and len(state[2]) == 1 and state[2][0].after["outcome"] == "error"
    assert len(state[3]) == 1
    assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 200


async def test_mismatched_response_is_503_and_cannot_expose_another_receipt(api, monkeypatch):
    """Проверить связь ответа провайдера с документом и выбранным режимом."""
    doc = await _document(api)
    provider = AsyncMock()
    provider.name = "stub"
    provider.status.return_value = DocSedResult(
        doc_id=uuid4(), provider="stub", external_id="unrelated", status="registered"
    )
    monkeypatch.setitem(app.dependency_overrides, get_sed_provider, lambda: provider)
    response = await api.client.get(f"{ROOT}/{doc['id']}/sed")
    assert response.status_code == 503 and response.json()["code"] == "sed_invalid_response"
    assert "unrelated" not in response.text


async def test_unready_attachment_prevents_registration(api):
    """Не включать незавершённое вложение в регистрационный снимок."""
    doc = await _document(api)
    async with api.sessions() as session, session.begin():
        session.add(
            DocAttachment(
                doc_id=UUID(doc["id"]),
                filename="pending.pdf",
                media_type="application/pdf",
                size_bytes=1,
                ready=False,
            )
        )
    assert (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).status_code == 409
    assert not (await _records(api, doc))[1]


async def test_registration_constraints_apply_in_database(api):
    """Проверить связь с документом, уникальность и допустимые статусы прямой записью."""
    doc = await _document(api)
    for changes in ({"provider": "other"}, {"status": "unknown"}, {"external_id": " "}, {"doc_id": uuid4()}):
        async with api.sessions() as session:
            with pytest.raises(IntegrityError):
                async with session.begin():
                    session.add(
                        DocSedRegistration(
                            **(
                                {
                                    "doc_id": UUID(doc["id"]),
                                    "provider": "stub",
                                    "external_id": "test",
                                    "status": "registered",
                                    "payload": {},
                                }
                                | changes
                            )
                        )
                    )
                    await session.flush()
    result = (await api.client.post(f"{ROOT}/{doc['id']}/sed/register")).json()
    another = await _document(api)
    async with api.sessions() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    DocSedRegistration(
                        doc_id=UUID(another["id"]),
                        provider="stub",
                        external_id=result["external_id"],
                        status="registered",
                        payload={},
                    )
                )
                await session.flush()
