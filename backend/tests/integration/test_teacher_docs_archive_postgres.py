"""Проверки архивирования документов, прав, повторов и отката на PostgreSQL."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from test_teacher_docs_api_postgres import DOC, ROOT
from test_teacher_docs_api_postgres import api as api
from test_teacher_docs_api_postgres import docs_dsn as docs_dsn

from app.core.access_deps import get_access_client
from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.teacher_docs import DocItem
from app.services.teacher_docs import TeacherDocsService

pytestmark = pytest.mark.integration


async def _document(api, status):
    response = await api.client.post(ROOT, json=DOC)
    assert response.status_code == 201
    doc = response.json()
    async with api.sessions() as session, session.begin():
        stored = await session.get(DocItem, UUID(doc["id"]))
        stored.status = status
    return doc


async def _state(api, doc):
    async with api.sessions() as session:
        doc_id = UUID(doc["id"])
        stored = await session.get(DocItem, doc_id)
        audits = list(
            await session.scalars(
                select(AuditRecord).where(AuditRecord.entity_id == doc_id, AuditRecord.action == "archived")
            )
        )
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(doc_id))))
        return stored.status, audits, events


@pytest.mark.parametrize("status", ["approved", "rejected"])
async def test_archive_repeat_and_concurrency_change_once_without_sed(api, monkeypatch, status):
    """Архивировать завершённый документ один раз, независимо от режима СЭД."""
    doc = await _document(api, status)
    monkeypatch.setattr(settings, "sed_provider", "real")
    responses = await asyncio.gather(*[api.client.post(f"{ROOT}/{doc['id']}/archive") for _ in range(3)])
    assert all(
        response.status_code == 200 and response.json()["status"] == "archived" for response in responses
    )
    assert all(response.headers["cache-control"] == "private, no-store" for response in responses)
    assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 200
    state = await _state(api, doc)
    assert state[0] == "archived" and len(state[1]) == 1 and len(state[2]) == 2
    assert state[1][0].after == {"status": "archived"}
    archive = (await api.client.get(ROOT, params={"status": "archived"})).json()
    assert [row["id"] for row in archive["items"]] == [doc["id"]]
    assert (await api.client.get(f"{ROOT}/{doc['id']}")).status_code == 200
    assert (
        await api.client.patch(f"{ROOT}/{doc['id']}", json={"title": "Позднее изменение"})
    ).status_code == 409


@pytest.mark.parametrize("status", ["draft", "in_review"])
async def test_archive_blocks_unfinished_document_without_events(api, status):
    """Не скрывать незавершённое согласование переводом в архив."""
    doc = await _document(api, status)
    response = await api.client.post(f"{ROOT}/{doc['id']}/archive")
    assert response.status_code == 409 and response.json()["code"] == "doc_not_finished"
    state = await _state(api, doc)
    assert state[0] == status and not state[1] and len(state[2]) == 1


@pytest.mark.parametrize("roles", [("teacher",), ("teacher", "admin"), ("methodist",), ("assistant",)])
async def test_foreign_roles_cannot_archive(api, monkeypatch, roles):
    """Сохранить область владельца даже при дополнительных ролях сотрудника."""
    doc = await _document(api, "approved")
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(api.other), "other", roles)
    )
    assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 403
    assert (await _state(api, doc))[0] == "approved"


async def test_archive_uses_separate_fresh_grant_even_on_replay(api, monkeypatch):
    """Не принимать устаревший кэш и чужое разрешение вместо doc_archive."""
    doc = await _document(api, "approved")
    cache = AsyncMock(get=AsyncMock(return_value=b"true"))
    access = AccessClient(api.provider, cache)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    api.provider.has_access.side_effect = lambda user, resource, identifier, action: action != "doc_archive"
    assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 403
    api.provider.has_access.side_effect = None
    api.provider.has_access.return_value = True
    assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 200
    api.provider.has_access.return_value = False
    assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 403
    cache.get.assert_not_awaited()
    api.provider.has_access.assert_awaited_with(str(api.actor), "teacher", str(api.actor), "doc_archive")
    assert len((await _state(api, doc))[1]) == 1


@pytest.mark.parametrize("failure_at", ["audit", "event"])
async def test_archive_rolls_back_status_audit_and_event_on_failure(api, monkeypatch, failure_at):
    """Откатить архивирование целиком и успешно повторить после устранения сбоя."""
    doc = await _document(api, "approved")

    def failed_audit(*args, **kwargs):
        raise ApiError(503, "audit_unavailable", "Аудит недоступен")

    async def failed_event(*args, **kwargs):
        raise ApiError(503, "events_unavailable", "Журнал событий недоступен")

    with monkeypatch.context() as context:
        if failure_at == "audit":
            context.setattr(TeacherDocsService, "_audit", failed_audit)
        else:
            context.setattr("app.services.teacher_docs.publish", failed_event)
        assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 503
    state = await _state(api, doc)
    assert state[0] == "approved" and not state[1] and len(state[2]) == 1
    assert (await api.client.post(f"{ROOT}/{doc['id']}/archive")).status_code == 200


async def test_archive_grant_does_not_expose_card_without_read_grant(api):
    """Не выдавать карточку и имена файлов в ответ на отдельное право архивирования."""
    doc = await _document(api, "approved")
    api.provider.has_access.side_effect = lambda user, resource, identifier, action: action == "doc_archive"
    response = await api.client.post(f"{ROOT}/{doc['id']}/archive")
    assert response.status_code == 200 and response.json() == {"id": doc["id"], "status": "archived"}
    assert (await api.client.get(f"{ROOT}/{doc['id']}")).status_code == 403
    assert (await api.client.get(ROOT, params={"status": "archived"})).status_code == 403


async def test_unknown_document_is_404_and_invalid_id_is_400(api):
    """Вернуть контролируемые ошибки для неверных идентификаторов архива."""
    assert (await api.client.post(f"{ROOT}/{uuid4()}/archive")).status_code == 404
    assert (await api.client.post(f"{ROOT}/invalid/archive")).status_code == 400
