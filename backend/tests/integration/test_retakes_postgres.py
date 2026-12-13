"""HTTP-история пересдач, блокировки, аудит и подтверждённые итоги."""

from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from test_gradebook_read_postgres import _headers
from test_gradebook_read_postgres import gradebook as gradebook
from test_gradebook_storage_postgres import migrated_gradebook as migrated_gradebook

from app.core.deps import User, get_current_user
from app.integrations.access import AccessClient
from app.main import app
from app.models.gradebook import RetakeHistory
from app.models.journal import AuditRecord, Statement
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


@pytest.mark.parametrize(
    "role", ["student", "parent", "teacher", "curator", "methodist", "offering-office", "admin"]
)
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
    assert (await client.get(path, headers=_headers("unassigned"))).status_code == 403
    assert (await client.get(path)).status_code == 401
    path = path.replace(str(gradebook.entry_id), str(uuid4()))
    assert (await client.get(path, headers=_headers(role))).status_code == 404


@pytest.mark.parametrize("positive", [True, False])
async def test_local_transition_requires_office_and_source_result(
    client, gradebook, attempt, monkeypatch, positive
):
    """Проверить назначение, проведение и подтверждение итога после закрытия источника."""
    path = gradebook.root.removesuffix("/semesters") + f"/retakes/{attempt}/transitions"
    payload = {"expected_state": None, "state": "scheduled", "reason": "Назначение пересдачи"}
    assert (await client.post(path, headers=_headers("student"), json=payload)).status_code == 403
    roles = ("methodist",)
    office_id = str(uuid4())
    managed_only = User(office_id, "office", roles, managed_group_ids=(gradebook.group,))
    assigned = User(office_id, "office", roles, gradebook_offering_ids=(gradebook.offering,))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: managed_only)
    access = AsyncMock()
    access.has_access.return_value = True
    app.state.access_client = AccessClient(access)
    assert (await client.post(path, json=payload)).status_code == 403
    access.has_access.assert_not_awaited()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: assigned)
    access.has_access.side_effect = [True, False]
    assert (await client.post(path, json=payload)).status_code == 403
    access.has_access.reset_mock(side_effect=True)
    access.has_access.return_value = True
    assert (await client.post(path, json=payload)).status_code == 200
    assert [call.args for call in access.has_access.await_args_list] == [
        (office_id, "offering", str(gradebook.offering), "retake_transition"),
        (office_id, "group", gradebook.group, "retake_transition"),
    ]
    payload.update(expected_state="scheduled", state="in_progress")
    assert (await client.post(path, json=payload)).status_code == 200
    assert (await client.post(path, json=payload)).status_code == 409
    terminal = {**payload, "expected_state": "in_progress", "state": "passed" if positive else "failed"}
    assert (await client.post(path, json=terminal)).status_code == 409
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(RetakeHistory)
            .where(RetakeHistory.id == attempt)
            .values(
                source_statement_status="closed",
                source_statement_closed_at=gradebook.now,
                source_result_id="source-result",
                result_value="5" if positive else "2",
                result_positive=positive,
            )
        )
        attempt_row = await session.get(RetakeHistory, attempt)
        document = Statement(
            id=uuid4(),
            offering_id=gradebook.offering,
            period_id=gradebook.period,
            version=1,
            status="signed",
            source_status="readyClose",
            source_guid=UUID(attempt_row.source_statement_id),
            rows=[],
        )
        session.add(document)
        document_id = document.id
    assert (await client.post(path, json=terminal)).status_code == 409
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(Statement)
            .where(Statement.id == document_id)
            .values(
                status="closed",
                source_status="closed",
                closed_at=gradebook.now,
            )
        )
    opposite = {**terminal, "state": "failed" if positive else "passed"}
    assert (await client.post(path, json=opposite)).status_code == 409
    response = await client.post(path, json=terminal)
    assert response.status_code == 200 and response.json()["state"] == terminal["state"]
    async with gradebook.sessions() as session:
        audits = (
            await session.scalars(
                select(AuditRecord).where(AuditRecord.entity == "retake").order_by(AuditRecord.created_at)
            )
        ).all()
        assert len(audits) == 3
        assert audits[0].before == {"state": None}
        assert audits[-1].before == {"state": "in_progress"}
        assert audits[-1].after["state"] == terminal["state"]
    history_path = gradebook.root.removesuffix("/semesters") + f"/assessments/{gradebook.entry_id}/retakes"
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(Statement)
            .where(Statement.id == document_id)
            .values(
                status="signed",
                source_status="readyClose",
                closed_at=None,
            )
        )
        saved = await session.get(RetakeHistory, attempt)
        fields = {
            "source": saved.source,
            "external_id": saved.external_id,
            "gradebook_entry_id": saved.gradebook_entry_id,
            "source_statement_id": saved.source_statement_id,
        }
        assert (
            await GradebookRepository(session).import_projection(
                RetakeHistory(
                    **fields,
                    observed_at=gradebook.now + timedelta(seconds=1),
                    source_statement_status="readyClose",
                )
            )
            == attempt
        )
    corrected = await client.get(history_path)
    assert corrected.status_code == 200
    item = corrected.json()["attempts"][0]
    assert item["state"] is None and item["result"] is None and item["status_label"] == "На исправлении"
    closed_again = gradebook.now + timedelta(seconds=2)
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(Statement)
            .where(Statement.id == document_id)
            .values(status="closed", source_status="closed", closed_at=closed_again)
        )
    stale = await client.get(history_path)
    assert stale.json()["attempts"][0]["state"] is None
    corrected_mark = "2" if positive else "4"
    corrected_outcome = "failed" if positive else "passed"
    updated_result = {
        **fields,
        "source_statement_status": "closed",
        "source_statement_closed_at": closed_again,
        "source_result_id": "confirmed-again",
        "result_value": corrected_mark,
        "result_positive": not positive,
    }
    async with gradebook.sessions.begin() as session:
        assert (
            await GradebookRepository(session).import_projection(
                RetakeHistory(
                    **updated_result,
                    observed_at=closed_again,
                )
            )
            == attempt
        )
    reconfirmed = await client.get(history_path)
    item = reconfirmed.json()["attempts"][0]
    assert item["state"] == corrected_outcome and item["result"] == corrected_mark
    assert item["status_label"] is None
    async with gradebook.sessions.begin() as session:
        assert (
            await GradebookRepository(session).import_projection(
                RetakeHistory(
                    **updated_result,
                    observed_at=closed_again + timedelta(seconds=1),
                    source_state=terminal["state"],
                )
            )
            == attempt
        )
    contradictory = (await client.get(history_path)).json()["attempts"][0]
    assert contradictory["state"] is None and contradictory["result"] is None
    assert contradictory["status_label"] == "На исправлении"
    async with gradebook.sessions() as session:
        assert (
            await session.scalar(select(RetakeHistory.local_state).where(RetakeHistory.id == attempt))
            == terminal["state"]
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity_id == attempt)
            )
            == 3
        )


async def test_locked_source_and_event_failure_roll_back(client, gradebook, attempt, monkeypatch):
    """Сохранить состояние и аудит при фиксации ведомости или ошибке outbox."""
    path = gradebook.root.removesuffix("/semesters") + f"/retakes/{attempt}/transitions"
    payload = {"expected_state": None, "state": "scheduled", "reason": "Назначение пересдачи"}
    office = User(str(uuid4()), "office", ("admin",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: office)
    access = AsyncMock()
    access.has_access.return_value = True
    app.state.access_client = AccessClient(access)
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(RetakeHistory)
            .where(RetakeHistory.id == attempt)
            .values(
                source_statement_status="readyClose",
            )
        )
    assert (await client.post(path, json=payload)).status_code == 409
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(RetakeHistory)
            .where(RetakeHistory.id == attempt)
            .values(
                source_statement_status="noMark",
            )
        )
    monkeypatch.setattr(
        "app.services.retakes.mark_gradebook_updated", AsyncMock(side_effect=RuntimeError("test"))
    )
    assert (await client.post(path, json=payload)).status_code == 500
    async with gradebook.sessions() as session:
        assert (
            await session.scalar(select(RetakeHistory.local_state).where(RetakeHistory.id == attempt)) is None
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity == "retake")
            )
            == 0
        )
