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
from app.models.journal import Statement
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


async def test_office_return_annul_reopen_preserve_archive_and_require_grants(statements_api, tmp_path):
    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    app.state.statement_files = LocalStatementFiles(tmp_path / "versions")
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    fixed = (await ctx.client.post(path + "/submit", json={"revision": 1})).json()
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    returned = await ctx.client.post(
        path + "/return",
        json={
            "revision": 1,
            "workflow_revision": fixed["workflow_revision"],
            "reason": "Исправление по запросу учебного офиса",
        },
    )
    assert returned.status_code == 200, returned.text
    assert returned.json()["workflow_state"] == "draft" and returned.json()["fixed_at"] is None
    archived_fixed = await ctx.client.get(path + f"/versions/{fixed['workflow_revision']}")
    assert archived_fixed.status_code == 200 and archived_fixed.json()["fixed_at"] == fixed["fixed_at"]
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200
    signed = await ctx.client.post(path + "/sign", json={"revision": 1})
    assert signed.status_code == 200, signed.text
    old_signed = signed.json()
    annulled = await ctx.client.post(
        path + "/annul",
        json={
            "revision": 1,
            "workflow_revision": old_signed["workflow_revision"],
            "reason": "Аннулирование ошибочной подписанной редакции",
        },
    )
    assert annulled.status_code == 200, annulled.text
    assert annulled.json()["signed_at"] is None and annulled.json()["signature_stub"] is False
    archived_signature = await ctx.client.get(path + f"/versions/{old_signed['workflow_revision']}")
    assert archived_signature.json()["signed_at"] == old_signed["signed_at"]
    pdf = await ctx.client.get(path + f"/versions/{old_signed['workflow_revision']}/pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200
    assert (await ctx.client.post(path + "/sign", json={"revision": 1})).status_code == 200
    closed = (await ctx.client.post(path + "/close", json={"revision": 1})).json()
    ctx.provider.has_access.side_effect = lambda user, resource, resource_id, permission: (
        permission in {"read", "write"}
    )
    body = {
        "revision": 1,
        "workflow_revision": closed["workflow_revision"],
        "reason": "Повторное открытие периода руководителем УО",
    }
    assert (await ctx.client.post(path + "/reopen", json=body)).status_code == 403
    ctx.provider.has_access.side_effect = None
    reopened = await ctx.client.post(path + "/reopen", json=body)
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["closed_at"] is None and reopened.json()["workflow_state"] == "draft"
    archived_closed = await ctx.client.get(path + f"/versions/{closed['workflow_revision']}")
    assert archived_closed.json()["closed_at"] == closed["closed_at"]
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}
        )
    ).status_code == 200
    grade = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
    )
    assert grade.status_code == 200, grade.text
    versions = await ctx.client.get(path + "/versions")
    assert versions.status_code == 200 and any(item["workflow_state"] == "closed" for item in versions.json())
    ctx.provider.has_access.return_value = False
    assert (await ctx.client.get(path + f"/versions/{closed['workflow_revision']}/pdf")).status_code == 403


@pytest.mark.parametrize("initial,target", [("formed", "readyClose"), ("signed", "closed")])
async def test_pending_master_progression_is_applied_without_date_invention(statements_api, initial, target):
    from app.repositories.statement_repository import StatementRepository
    from app.schemas.statements import SourceStatement

    ctx = statements_api
    first = await prepare(ctx)
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    path = f"/api/v1/statements/{first['id']}"
    local = await ctx.client.post(path + "/submit", json={"revision": 1})
    assert local.status_code == 200
    if initial == "signed":
        local = await ctx.client.post(path + "/sign", json={"revision": 1})
        assert local.status_code == 200
    current = local.json()
    incoming = SourceStatement.model_validate(
        {key: value for key, value in current.items() if key not in {"id", "imported_at"}}
    )
    incoming.workflow_state = None
    incoming.source_status = target
    incoming.signed_at, incoming.signed_by, incoming.signature_stub = None, None, False
    incoming.source_signature_confirmed = target == "readyClose"
    ctx.source.snapshot = incoming
    accepted = await prepare(ctx)
    assert accepted["workflow_state"] == ("signed" if target == "readyClose" else "closed")
    assert accepted["closed_at"] is None
    async with ctx.sessions() as session:
        record = await session.get(Statement, UUID(first["id"]))
        assert record.status == accepted["workflow_state"]
        if target == "closed":
            assert await StatementRepository(session).period_closed(ctx.offering_id, ctx.period)
    if target == "closed":
        ctx.source.snapshot = incoming.model_copy(
            update={
                "source_guid": uuid4(),
                "source_status": "draft",
                "workflow_state": None,
                "fixed_at": None,
            },
            deep=True,
        )
        peer = await prepare(ctx)
        denied = await ctx.client.patch(
            f"/api/v1/statements/{peer['id']}",
            json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]},
        )
        assert denied.status_code == 403


@pytest.mark.parametrize("stage,target", [("formed", "readyClose"), ("signed", "closed")])
async def test_pending_stage_without_dates_accepts_master_progress_but_rejects_regression(
    statements_api, stage, target
):
    from test_statement_t11_postgres import state

    ctx = statements_api
    ctx.source.snapshot.source_status = stage
    first = await prepare(ctx)
    async with ctx.sessions.begin() as session:
        await session.execute(
            update(Statement)
            .where(Statement.id == UUID(first["id"]))
            .values(workflow_state=stage, local_pending=True)
        )
    ctx.source.snapshot.source_status = target
    ctx.source.snapshot.source_signature_confirmed = target == "readyClose"
    accepted = await prepare(ctx)
    assert accepted["workflow_state"] == ("signed" if target == "readyClose" else "closed")
    assert accepted["fixed_at"] is None and accepted["signed_at"] is None and accepted["closed_at"] is None
    before = await state(ctx, first["id"])
    ctx.source.snapshot.source_status = "draft"
    ctx.source.snapshot.source_signature_confirmed = False
    refused = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    assert refused.status_code == 409
    assert await state(ctx, first["id"]) == before
    ctx.source.snapshot.source_status = target
    ctx.source.snapshot.source_signature_confirmed = target == "readyClose"
    ctx.source.snapshot.rows[0].final_mark = "2"
    changed = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    assert changed.status_code == 409
    assert await state(ctx, first["id"]) == before
    if target == "readyClose":
        app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
        ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
        close = await ctx.client.post(f"/api/v1/statements/{first['id']}/close", json={"revision": 1})
        assert close.status_code == 409 and close.json()["code"] == "statement_signature_required"


async def test_reimport_historical_closed_does_not_close_reopened_period(statements_api):
    from app.repositories.statement_repository import StatementRepository
    from app.repositories.statement_state import read_statement_status

    ctx = statements_api
    ctx.source.snapshot.source_status = "closed"
    first = await prepare(ctx)
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"source_guid": uuid4()}, deep=True)
    second = await prepare(ctx)
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    path = f"/api/v1/statements/{first['id']}"
    reopened = await ctx.client.post(
        path + "/reopen",
        json={
            "revision": 1,
            "workflow_revision": first["workflow_revision"],
            "reason": "Открытие периода по решению руководителя",
        },
    )
    assert reopened.status_code == 200, reopened.text
    repeated = await prepare(ctx)
    assert repeated["workflow_revision"] == second["workflow_revision"]
    async with ctx.sessions() as session:
        record = await session.get(Statement, UUID(second["id"]))
        assert record.period_generation == 1
        assert not await StatementRepository(session).period_closed(ctx.offering_id, ctx.period)
        assert await read_statement_status(session, ctx.offering_id) == "draft"
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200
    assert (await ctx.client.post(path + "/sign", json={"revision": 1})).status_code == 200
    closed = await ctx.client.post(path + "/close", json={"revision": 1})
    assert closed.status_code == 200, closed.text
    async with ctx.sessions() as session:
        assert await StatementRepository(session).period_closed(ctx.offering_id, ctx.period)
        assert await read_statement_status(session, ctx.offering_id) == "closed"


@pytest.mark.parametrize("extension", ["pdf", "xlsx"])
async def test_files_api_persists_bytes_ttl_revocation_and_integrity(statements_api, tmp_path, extension):
    from datetime import timedelta
    from hashlib import sha256
    from io import BytesIO

    from openpyxl import load_workbook
    from pypdf import PdfReader
    from test_statement_t11_postgres import state

    from app.models.statement_support import StatementFile

    ctx = statements_api
    root = tmp_path / "files-api"
    app.state.statement_files = LocalStatementFiles(root)
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    before = await state(ctx, first["id"])
    stamp = datetime.now(UTC)
    created = await ctx.client.post(path + "/exports", json={"format": extension})
    assert created.status_code == 201, created.text
    metadata = created.json()
    assert metadata["file_id"] and metadata["template_id"] == "lks_v1"
    expires = datetime.fromisoformat(metadata["expires_at"].replace("Z", "+00:00"))
    assert 899 <= (expires - stamp).total_seconds() <= 901
    downloaded = await ctx.client.get(metadata["download_url"])
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == metadata["media_type"]
    assert len(downloaded.content) == metadata["size_bytes"]
    assert sha256(downloaded.content).hexdigest() == metadata["sha256"]
    if extension == "pdf":
        text = "".join(page.extract_text() for page in PdfReader(BytesIO(downloaded.content)).pages)
    else:
        text = " ".join(
            str(cell.value) for row in load_workbook(BytesIO(downloaded.content)).active for cell in row
        )
    assert "Обычная ведомость" in text and "Алгебра" in text and "Тестовый Студент" in text
    assert await state(ctx, first["id"]) == before
    wrong = metadata["download_url"][:-1] + ("A" if metadata["download_url"][-1] != "A" else "B")
    assert (await ctx.client.get(wrong)).status_code == 404
    ctx.provider.has_access.return_value = False
    assert (await ctx.client.post(path + "/exports", json={"format": extension})).status_code == 403
    assert (await ctx.client.get(metadata["download_url"])).content == downloaded.content
    ctx.provider.has_access.return_value = True
    async with ctx.sessions() as session:
        file = await session.get(StatementFile, UUID(metadata["file_id"]))
        object_key = file.object_key
    (root / object_key).write_bytes(b"corrupted")
    assert (await ctx.client.get(metadata["download_url"])).status_code == 503
    (root / object_key).write_bytes(downloaded.content)
    async with ctx.sessions.begin() as session:
        await session.execute(
            update(StatementFile)
            .where(StatementFile.id == UUID(metadata["file_id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert (await ctx.client.get(metadata["download_url"])).status_code == 410
    assert await state(ctx, first["id"]) == before


async def test_export_storage_failure_has_no_file_metadata_or_subject_writes(statements_api):
    from test_statement_t11_postgres import state

    from app.core.errors import ApiError
    from app.models.statement_support import StatementFile

    ctx = statements_api
    first = await prepare(ctx)
    before = await state(ctx, first["id"])
    app.state.statement_files = AsyncMock()
    app.state.statement_files.put.side_effect = ApiError(503, "statement_files_unavailable", "Тестовый отказ")
    failed = await ctx.client.post(f"/api/v1/statements/{first['id']}/exports", json={"format": "pdf"})
    assert failed.status_code == 503
    assert await state(ctx, first["id"]) == before
    async with ctx.sessions() as session:
        assert not list(
            await session.scalars(
                select(StatementFile).where(StatementFile.statement_id == UUID(first["id"]))
            )
        )
