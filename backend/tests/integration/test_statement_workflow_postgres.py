"""Сквозной HTTP-цикл штатной политики с настоящим общим расчётом и файлами."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from test_statement_t11_postgres import rating_world as _rating_world
from test_statement_t11_postgres import statements_api as _statements_api
from test_statements_postgres import prepare

from app.core.deps import User
from app.events.statement_delivery import deliver_statement_event
from app.integrations.access import AccessClient
from app.integrations.statement_files import LocalStatementFiles
from app.main import app
from app.models.grading_scale import GradingScale
from app.models.statement_support import StatementEvent, StatementRevision
from app.services.statement_policy import StatementWorkflowPolicy

rating_world, statements_api = _rating_world, _statements_api
pytestmark = pytest.mark.integration


async def test_default_policy_real_http_cycle_with_calculation_files_and_events(rating_world, tmp_path):
    """Пройти журнал → явный расчёт → файлы → фиксация → stub → закрытие штатной policy."""
    w, ctx = rating_world, rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    app.state.statement_files = LocalStatementFiles(tmp_path / "files")
    async with ctx.sessions.begin() as session:
        await session.execute(update(GradingScale).values(values=["2", "3", "4", "5"]))
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    initial = (await ctx.client.get(path)).json()
    grade = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={
            "items": [
                {
                    "student_id": str(ctx.student_id),
                    "lesson_id": str(lesson),
                    "value": "5",
                    "grade_type": "current",
                }
                for lesson in w.lessons
            ]
        },
    )
    assert grade.status_code == 200, grade.text
    attendance = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/attendance:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={
            "lesson_id": str(w.lessons[1]),
            "items": [{"student_id": str(ctx.student_id), "status": "present"}],
        },
    )
    assert attendance.status_code == 200, attendance.text
    assert (await ctx.client.get(path)).json()["rows"] == initial["rows"]
    filled = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4", "final_points": 6}]}
    )
    assert filled.status_code == 200, filled.text
    refreshed = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["rows"][0]["current_rating"] == "6.0"
    assert refreshed.json()["rows"][0]["total"] == "9.0"
    for extension, magic in [("pdf", b"%PDF-"), ("excel", b"PK")]:
        response = await ctx.client.get(path + "/" + extension)
        assert response.status_code == 200 and response.content.startswith(magic)
    assert list((tmp_path / "files").rglob("*.pdf"))
    fixed = await ctx.client.post(path + "/submit", json={"revision": 1})
    assert fixed.status_code == 200 and fixed.json()["workflow_state"] == "formed", fixed.text
    signed = await ctx.client.post(path + "/sign", json={"revision": 1})
    assert signed.status_code == 200 and signed.json()["signature_stub"] is True, signed.text
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    closed = await ctx.client.post(path + "/close", json={"revision": 1})
    assert closed.status_code == 200 and closed.json()["workflow_state"] == "closed", closed.text
    assert closed.json()["version"] == 1 and closed.json()["workflow_revision"] > 1
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "2"}]}
        )
    ).status_code == 403
    assert (
        await ctx.client.post(
            f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
            json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
        )
    ).status_code == 403
    async with ctx.sessions() as session:
        events = list(
            await session.scalars(
                select(StatementEvent)
                .where(StatementEvent.statement_id == UUID(first["id"]))
                .order_by(StatementEvent.created_at)
            )
        )
        assert [event.event_type for event in events] == ["statement.formed", "statement.closed"]
        revisions = list(
            await session.scalars(
                select(StatementRevision).where(StatementRevision.statement_id == UUID(first["id"]))
            )
        )
        assert len(revisions) >= 5
        assert any(revision.snapshot["signature_stub"] is True for revision in revisions)
    publisher = AsyncMock()
    publisher.publish.side_effect = OSError("Нет подтверждения")
    with pytest.raises(OSError):
        await deliver_statement_event(ctx.sessions, publisher)
    event_id = publisher.publish.call_args.args[0]["id"]
    publisher.publish.side_effect = None
    assert await deliver_statement_event(ctx.sessions, publisher) == "delivered"
    assert publisher.publish.call_args.args[0]["id"] == event_id
    assert await deliver_statement_event(ctx.sessions, publisher) == "delivered"
    assert await deliver_statement_event(ctx.sessions, publisher) == "idle"


@pytest.mark.parametrize("status", ["draft", "formed", "signed"])
async def test_import_permuted_slots_preserves_saved_order_and_accepts_closure(statements_api, status):
    from app.models.journal import AuditRecord
    from app.models.tandem_outbox import TandemOutbox
    from app.schemas.statements import StatementRow

    ctx = statements_api
    ctx.source.snapshot.source_status = status
    ctx.source.snapshot.rows.append(
        StatementRow(
            source_slot_id="9",
            student_id=ctx.student_id,
            group_id=ctx.group,
            student_name="Синтетический студент",
            final_mark="4",
        )
    )
    # Сохранённый порядок намеренно не совпадает с сортировкой ID.
    first = await prepare(ctx)
    async with ctx.sessions() as session:
        audit_count = len(list(await session.scalars(select(AuditRecord))))
        outbox_count = len(list(await session.scalars(select(TandemOutbox))))
    ctx.source.snapshot.rows.reverse()
    again = await prepare(ctx)
    assert again["rows"] == first["rows"] and again["workflow_revision"] == first["workflow_revision"]
    async with ctx.sessions() as session:
        assert len(list(await session.scalars(select(AuditRecord)))) == audit_count
        assert len(list(await session.scalars(select(TandemOutbox)))) == outbox_count
    ctx.source.snapshot.closed_at = datetime.now(UTC)
    closed = await prepare(ctx)
    assert closed["rows"] == first["rows"] and closed["closed_at"] is not None
    ctx.source.snapshot.rows[0].final_mark = "2"
    response = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    assert response.status_code == 409


@pytest.mark.parametrize("raw_status", ["fixDocument", "readyClose"])
async def test_source_alias_stage_can_be_reimported_without_dates(statements_api, raw_status):
    ctx = statements_api
    ctx.source.snapshot.source_status = raw_status
    first = await prepare(ctx)
    repeated = await prepare(ctx)
    assert repeated["rows"] == first["rows"] and repeated["workflow_revision"] == first["workflow_revision"]


async def test_independent_source_signature_fact_is_not_overwritten_by_unread_signature(statements_api):
    ctx = statements_api
    ctx.source.snapshot.source_status = "noMark"
    first = await prepare(ctx)
    ctx.source.snapshot.source_status = "readyClose"
    ctx.source.snapshot.fixed_at = datetime.now(UTC)
    ctx.source.snapshot.source_signature_confirmed = True
    confirmed = await prepare(ctx)
    assert confirmed["source_signature_confirmed"] is True
    assert confirmed["signed_at"] is None and confirmed["signature_stub"] is False
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    closed = await ctx.client.post(f"/api/v1/statements/{first['id']}/close", json={"revision": 1})
    assert closed.status_code == 200, closed.text


@pytest.mark.parametrize("action", ["submit", "sign"])
async def test_teacher_methodist_foreign_offering_requires_office_grant(statements_api, action):
    ctx = statements_api
    if action == "sign":
        ctx.source.snapshot.source_status = "formed"
        ctx.source.snapshot.fixed_at = datetime.now(UTC)
    first = await prepare(ctx)
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    ctx.user["current"] = User(str(ctx.outsider), "test", ("teacher", "methodist"))

    async def access(user_id, resource, resource_id, permission):
        return permission in {"read", "write"}

    ctx.provider.has_access.side_effect = access
    denied = await ctx.client.post(f"/api/v1/statements/{first['id']}/{action}", json={"revision": 1})
    assert denied.status_code == 403 and denied.json()["code"] == "insufficient_scope"
