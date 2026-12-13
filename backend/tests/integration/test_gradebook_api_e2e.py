"""Сквозная API-приёмка зачётки через HTTP/TCP и настоящий PostgreSQL."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import select
from starlette.types import Receive, Scope, Send
from test_gradebook_read_postgres import _headers
from test_gradebook_read_postgres import gradebook as gradebook
from test_gradebook_storage_postgres import migrated_gradebook as migrated_gradebook

from app.events.types import GRADEBOOK_UPDATED
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubGrant
from app.main import app
from app.models.gradebook import GradebookEntry, RetakeHistory, TranscriptSnapshot
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.repositories.gradebook_repository import GradebookRepository
from app.repositories.statement_repository import StatementRepository
from app.schemas.statements import SourceStatement, StatementRow

pytestmark = pytest.mark.e2e


@pytest.fixture
async def http_api(gradebook, unused_tcp_port):
    """Открыть реальный HTTP-порт с тестовыми ресурсами через штатный app.state."""
    request_in_progress = asyncio.Lock()

    async def serve_request(scope: Scope, receive: Receive, send: Send) -> None:
        async with request_in_progress:
            await app(scope, receive, send)

    async def wait_for_request_cleanup(response: httpx.Response) -> None:
        await response.aread()
        # HTTP-ответ может прийти до закрытия сессии на общем соединении фикстуры.
        async with asyncio.timeout(10), request_in_progress:
            pass

    server = uvicorn.Server(
        uvicorn.Config(
            serve_request,
            host="127.0.0.1",
            port=unused_tcp_port,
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
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{unused_tcp_port}",
            timeout=10,
            event_hooks={"response": [wait_for_request_cleanup]},
        ) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, timeout=10)


def _office_grants(gradebook, role, resources=("offering", "group")):
    policy = app.state.access_stub.policy
    principal = next(row for row in policy.principals if row.login == role)
    added = tuple(
        StubGrant(
            user_id=principal.id,
            resource=resource,
            resource_id=str(gradebook.offering) if resource == "offering" else gradebook.group,
            actions=("retake_transition",),
        )
        for resource in resources
    )
    provider = StubAccessProvider(policy.model_copy(update={"grants": policy.grants + added}))
    app.state.access_stub, app.state.access_client = provider, AccessClient(provider)


async def _entry(gradebook, *, external_id="algebra", **changes):
    fields = {
        **gradebook.entry_fields,
        "external_id": external_id,
        "offering_id": gradebook.offering,
        "publication_state": "published",
        "result_value": "5",
        "result_positive": True,
        "source_result_id": f"result-{external_id}",
        "source_statement_id": str(gradebook.statement_guid),
        "source_statement_closed_at": gradebook.now,
        **changes,
    }
    async with gradebook.sessions.begin() as session:
        return await GradebookRepository(session).import_projection(GradebookEntry(**fields))


async def _plan(gradebook, disciplines):
    async with gradebook.sessions.begin() as session:
        await GradebookRepository(session).import_projection(
            TranscriptSnapshot(
                source="tandem",
                external_id=str(gradebook.student),
                student_id=gradebook.student,
                observed_at=gradebook.now + timedelta(seconds=1),
                book_number="А-001",
                source_plan_id="assigned-plan",
                plan_disciplines=disciplines,
            )
        )


def _problem(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["status"] == status and body["code"] and body["trace_id"]
    assert body["trace_id"] == response.headers["x-request-id"]
    assert "etag" not in response.headers


async def test_publication_progress_correction_and_reimport(http_api, gradebook):
    """Пройти два семестра, 0/50/100 процентов, исправление и повторный импорт."""
    root = gradebook.root.removesuffix("/semesters")
    headers = _headers("student")
    await _plan(
        gradebook, {str(gradebook.discipline): ["exam", "project"], str(gradebook.other_discipline): ["exam"]}
    )
    initial = await http_api.get(f"{root}/progress", headers=headers)
    assert initial.json() == {"percent": 0.0, "status": "available"}
    await _entry(
        gradebook,
        external_id="project",
        semester=2,
        plan_attestation_id="project",
        source_statement_id=str(uuid4()),
        observed_at=gradebook.now + timedelta(seconds=2),
    )
    partial = await http_api.get(
        f"{root}/progress", headers=headers | {"If-None-Match": initial.headers["etag"]}
    )
    assert partial.status_code == 200 and partial.json()["percent"] == 50.0
    semesters = await http_api.get(gradebook.root, headers=headers)
    assert [row["semester"] for row in semesters.json()["semesters"]] == [1, 2]
    await _entry(
        gradebook,
        external_id="physics",
        discipline_id=str(gradebook.other_discipline),
        offering_id=gradebook.second_offering,
        result_value="4",
        source_statement_id=str(uuid4()),
        observed_at=gradebook.now + timedelta(seconds=3),
    )
    completed = await http_api.get(f"{root}/progress", headers=headers)
    assert completed.json()["percent"] == 100.0
    document = SourceStatement(
        source_guid=gradebook.statement_guid,
        offering_id=gradebook.offering,
        period_id=gradebook.period,
        kind="regular",
        source_status="readyClose",
        version=1,
        discipline="Алгебра",
        period="Семестр",
        fixed_at=gradebook.now,
        signed_at=gradebook.now,
        signature_observed=True,
        rows=[
            StatementRow(
                source_slot_id="slot",
                student_id=gradebook.student,
                group_id=gradebook.group,
                student_name="Студент",
            )
        ],
    )
    async with gradebook.sessions.begin() as session:
        await StatementRepository(session).save(document, gradebook.teacher, imported=True)
    discipline_path = f"{gradebook.root}/1/disciplines/{gradebook.discipline}"
    corrected = await http_api.get(discipline_path, headers=headers)
    [assessment] = corrected.json()["assessments"]
    assert assessment["result"] is None and assessment["status_label"] == "На исправлении"
    invalidated = await http_api.get(
        f"{root}/progress", headers=headers | {"If-None-Match": completed.headers["etag"]}
    )
    assert invalidated.status_code == 200 and invalidated.json()["percent"] == 50.0
    closed_at = gradebook.now + timedelta(seconds=4)
    async with gradebook.sessions.begin() as session:
        await StatementRepository(session).save(
            document.model_copy(update={"source_status": "closed", "closed_at": closed_at}),
            gradebook.teacher,
            imported=True,
        )
    assert (await http_api.get(f"{root}/progress", headers=headers)).json()["percent"] == 50.0
    fields = {"observed_at": gradebook.now + timedelta(seconds=5), "source_statement_closed_at": closed_at}
    assert await _entry(gradebook, **fields) == gradebook.entry_id
    refreshed = await http_api.get(
        discipline_path, headers=headers | {"If-None-Match": corrected.headers["etag"]}
    )
    assert refreshed.status_code == 200 and refreshed.json()["assessments"][0]["result"]["value"] == "5"
    assert (await http_api.get(f"{root}/progress", headers=headers)).json()["percent"] == 100.0
    assert await _entry(gradebook, **fields) == gradebook.entry_id
    repeated = await http_api.get(
        discipline_path, headers=headers | {"If-None-Match": refreshed.headers["etag"]}
    )
    assert repeated.status_code == 304 and not repeated.content


@pytest.mark.parametrize("positive", [True, False])
async def test_office_retake_journey_and_confirmed_progress(http_api, gradebook, positive):
    """Провести попытку УО до подтверждённого итога и сверить аудит, историю и прогресс."""
    root = gradebook.root.removesuffix("/semesters")
    await _plan(gradebook, {str(gradebook.discipline): ["exam"]})
    await _entry(
        gradebook, observed_at=gradebook.now + timedelta(seconds=2), result_value="2", result_positive=False
    )
    source_guid = uuid4()
    fields = {
        "source": "tandem",
        "external_id": "attempt",
        "gradebook_entry_id": gradebook.entry_id,
        "source_statement_id": str(source_guid),
        "source_statement_status": "noMark",
        "observed_at": gradebook.now,
    }
    async with gradebook.sessions.begin() as session:
        attempt = await GradebookRepository(session).import_projection(RetakeHistory(**fields))
    history_path = f"{root}/assessments/{gradebook.entry_id}/retakes"
    old_history = await http_api.get(history_path, headers=_headers("student"))
    _office_grants(gradebook, "methodist")
    path = f"{root}/retakes/{attempt}/transitions"
    change = {"expected_state": None, "state": "scheduled", "reason": "Назначение пересдачи"}
    assert (await http_api.post(path, headers=_headers("methodist"), json=change)).status_code == 200
    _problem(await http_api.post(path, headers=_headers("methodist"), json=change), 409)
    _problem(
        await http_api.post(
            path,
            headers=_headers("methodist"),
            json={**change, "expected_state": "scheduled", "state": "passed"},
        ),
        422,
    )
    change.update(expected_state="scheduled", state="in_progress")
    assert (await http_api.post(path, headers=_headers("methodist"), json=change)).status_code == 200
    terminal = {**change, "expected_state": "in_progress", "state": "passed" if positive else "failed"}
    _problem(await http_api.post(path, headers=_headers("methodist"), json=terminal), 409)
    result = "5" if positive else "2"
    async with gradebook.sessions.begin() as session:
        await GradebookRepository(session).import_projection(
            RetakeHistory(
                **{
                    **fields,
                    "observed_at": gradebook.now + timedelta(seconds=3),
                    "source_statement_status": "closed",
                    "source_statement_closed_at": gradebook.now,
                    "source_result_id": "attempt-result",
                    "result_value": result,
                    "result_positive": positive,
                }
            )
        )
    await _entry(
        gradebook,
        observed_at=gradebook.now + timedelta(seconds=4),
        result_value=result,
        result_positive=positive,
        source_statement_id=str(source_guid),
        source_result_id="attempt-result",
    )
    final = await http_api.post(path, headers=_headers("methodist"), json=terminal)
    assert final.status_code == 200 and final.json()["state"] == terminal["state"]
    history = await http_api.get(
        history_path, headers=_headers("student", **{"If-None-Match": old_history.headers["etag"]})
    )
    assert history.status_code == 200 and history.json()["attempts"][0]["result"] == result
    assert (await http_api.get(f"{root}/progress", headers=_headers("student"))).json()["percent"] == (
        100.0 if positive else 0.0
    )
    async with gradebook.sessions() as session:
        audits = (await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == attempt))).all()
        assert len(audits) == 3 and all(row.after["reason"] == change["reason"] for row in audits)
        office = next(row for row in app.state.access_stub.policy.principals if row.login == "methodist")
        assert {row.actor_id for row in audits} == {office.id}
        events = (
            await session.scalars(select(OutboxEvent).where(OutboxEvent.event_type == GRADEBOOK_UPDATED))
        ).all()
        assert sum(row.data["reason"] == "retake_state" for row in events) == 3


@pytest.mark.parametrize("role", ["student", "parent", "teacher", "curator", "methodist", "admin"])
async def test_role_read_scopes_over_http(http_api, gradebook, role):
    """Сверить доступные данные шести ролей и отдельную область преподавателя."""
    root = gradebook.root.removesuffix("/semesters")
    headers = _headers(role)
    semesters = await http_api.get(gradebook.root, headers=headers)
    assert semesters.status_code == 200
    assert semesters.json()["book_number"] == (None if role == "teacher" else "А-001")
    semester = await http_api.get(f"{gradebook.root}/1", headers=headers)
    assert semester.status_code == 200
    assert len(semester.json()["assessments"]) == (1 if role == "teacher" else 2)
    progress = await http_api.get(f"{root}/progress", headers=headers)
    if role == "teacher":
        _problem(progress, 403)
    else:
        assert progress.status_code == 200 and progress.json()["status"] == "plan_unavailable"
    offering = await http_api.get(f"{root}/progress/offerings/{gradebook.offering}", headers=headers)
    assert offering.status_code == 200 and "percent" not in offering.json()
    history = await http_api.get(f"{root}/assessments/{gradebook.entry_id}/retakes", headers=headers)
    assert history.status_code == 200 and history.json()["attempts"] == []


async def test_read_and_transition_denials_do_not_leak_or_write(http_api, gradebook):
    """Отклонить чужие данные, отозванное чтение и запись без области или двух grants."""
    root = gradebook.root.removesuffix("/semesters")
    async with gradebook.sessions.begin() as session:
        attempt = await GradebookRepository(session).import_projection(
            RetakeHistory(
                source="tandem",
                external_id="attempt",
                observed_at=gradebook.now,
                gradebook_entry_id=gradebook.entry_id,
                source_statement_id=str(uuid4()),
                source_statement_status="noMark",
            )
        )
    paths = [
        gradebook.root,
        f"{gradebook.root}/1",
        f"{gradebook.root}/1/disciplines/{gradebook.discipline}",
        f"{root}/progress",
        f"{root}/progress/offerings/{gradebook.offering}",
        f"{root}/assessments/{gradebook.entry_id}/retakes",
    ]
    for path in paths:
        _problem(await http_api.get(path), 401)
        _problem(await http_api.get(path, headers=_headers("other", **{"If-None-Match": "*"})), 403)
    path = f"{root}/retakes/{attempt}/transitions"
    payload = {"expected_state": None, "state": "scheduled", "reason": "Назначение пересдачи"}
    _problem(await http_api.post(path, json=payload), 401)
    for role in ("student", "parent", "teacher", "curator", "methodist", "admin", "unassigned"):
        _problem(await http_api.post(path, headers=_headers(role), json=payload), 403)
    _office_grants(gradebook, "methodist", resources=("offering",))
    _problem(await http_api.post(path, headers=_headers("methodist"), json=payload), 403)
    _office_grants(gradebook, "unassigned")
    _problem(await http_api.post(path, headers=_headers("unassigned"), json=payload), 403)
    gradebook.install_access(exclude="student")
    for path in paths:
        _problem(await http_api.get(path, headers=_headers("student", **{"If-None-Match": "*"})), 403)
    async with gradebook.sessions() as session:
        assert (await session.get(RetakeHistory, attempt)).local_state is None
        assert not (await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == attempt))).all()
