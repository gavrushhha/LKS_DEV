"""HTTP-история пересдач, блокировки, аудит и недоступная доставка."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from test_gradebook_read_postgres import _headers
from test_gradebook_read_postgres import gradebook as gradebook
from test_gradebook_storage_postgres import migrated_gradebook as migrated_gradebook

from app.core.deps import User, get_current_user
from app.integrations.access import AccessClient
from app.main import app
from app.models.gradebook import RetakeHistory
from app.models.journal import AuditRecord
from app.repositories.gradebook_repository import GradebookRepository

pytestmark = pytest.mark.integration


@pytest.fixture
async def attempt(gradebook):
    """Импортировать существующую попытку без выдуманной нумерации."""
    async with gradebook.sessions.begin() as session:
        attempt_id = await GradebookRepository(session).import_projection(
            RetakeHistory(
                source="tandem",
                external_id="retake-slot",
                observed_at=gradebook.now,
                gradebook_entry_id=gradebook.entry_id,
                source_statement_id=str(uuid4()),
                source_statement_status="noMark",
            )
        )
    return attempt_id


@pytest.mark.parametrize("role", ["student", "parent", "teacher", "curator", "methodist", "admin"])
async def test_history_scope_and_conditional_get(client, gradebook, attempt, role):
    """Прочитать попытки доступной аттестации и проверить 304."""
    path = gradebook.root.removesuffix("/semesters") + f"/assessments/{gradebook.entry_id}/retakes"
    response = await client.get(path, headers=_headers(role))
    assert response.status_code == 200
    item = response.json()["attempts"][0]
    assert item["id"] == str(attempt) and item["state"] is None and item["attempt_number"] is None
    repeat = await client.get(path, headers=_headers(role, **{"If-None-Match": response.headers["etag"]}))
    assert repeat.status_code == 304 and not repeat.content
    assert (await client.get(path, headers=_headers("other", **{"If-None-Match": "*"}))).status_code == 403
    assert (await client.get(path)).status_code == 401
    path = path.replace(str(gradebook.entry_id), str(uuid4()))
    assert (await client.get(path, headers=_headers(role))).status_code == 404


async def test_transition_grants_delivery_and_audit(client, gradebook, attempt, monkeypatch):
    """Проверить отказы, успешный переход и неизменность аудита при ошибке доставки."""
    path = gradebook.root.removesuffix("/semesters") + f"/retakes/{attempt}/transitions"
    payload = {"expected_state": "scheduled", "state": "in_progress", "reason": "Начало пересдачи"}
    assert (await client.post(path, headers=_headers("student"), json=payload)).status_code == 403
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(RetakeHistory).where(RetakeHistory.id == attempt).values(local_state="scheduled")
        )
    office = User(str(uuid4()), "office", ("methodist",), managed_group_ids=(gradebook.group,))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: office)
    access = AsyncMock()
    access.has_access.return_value = False
    app.state.access_client = AccessClient(access)
    assert (await client.post(path, json=payload)).status_code == 403
    access.has_access.return_value = True
    assert (await client.post(path, json=payload)).status_code == 503
    async with gradebook.sessions() as session:
        assert (
            await session.scalar(select(RetakeHistory.local_state).where(RetakeHistory.id == attempt))
            == "scheduled"
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity == "retake")
            )
            == 0
        )
    delivery = AsyncMock()
    app.state.retake_delivery = delivery
    success = await client.post(path, json=payload)
    assert success.status_code == 200 and success.json()["state"] == "in_progress"
    delivery.enqueue.assert_awaited_once()
    async with gradebook.sessions() as session:
        audit = (await session.scalars(select(AuditRecord).where(AuditRecord.entity == "retake"))).one()
        assert audit.before == {"state": "scheduled"}
        assert audit.after == {"state": "in_progress", "reason": "Начало пересдачи"}
    assert (await client.post(path, json=payload)).status_code == 422
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(RetakeHistory)
            .where(RetakeHistory.id == attempt)
            .values(source_statement_status="readyClose")
        )
    assert (
        await client.post(path, json={**payload, "expected_state": "in_progress", "state": "passed"})
    ).status_code == 409
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(RetakeHistory).where(RetakeHistory.id == attempt).values(source_statement_status="noMark")
        )
    delivery.enqueue.side_effect = ConnectionError("delivery test failure")
    failed = await client.post(path, json={**payload, "expected_state": "in_progress", "state": "passed"})
    assert failed.status_code == 503
    async with gradebook.sessions() as session:
        assert (
            await session.scalar(select(RetakeHistory.local_state).where(RetakeHistory.id == attempt))
            == "in_progress"
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity == "retake")
            )
            == 1
        )
