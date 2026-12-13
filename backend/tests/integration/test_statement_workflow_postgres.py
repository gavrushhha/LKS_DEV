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
from app.models.outbox import OutboxEvent
from app.models.statement_support import StatementEvent, StatementRevision
from app.repositories.statement_repository import StatementRepository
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
        assert await session.scalar(select(OutboxEvent.id).where(OutboxEvent.subject == first["id"])) is None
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
    ctx.source.snapshot.source_status = "newUnsupported"
    ctx.source.snapshot.closed_at = datetime.now(UTC)
    await prepare(ctx)
    async with ctx.sessions() as session:
        historical = await session.get(Statement, UUID(second["id"]))
        assert historical.period_generation == 1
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


async def _install_reader(ctx, tmp_path, current, target, *, fixed_at=None):
    import json
    from decimal import Decimal
    from types import SimpleNamespace

    from app.source.tandem.statement_reader import TandemStatementSource

    row = current["rows"][0]
    journal, wpe, group_guid = uuid4(), uuid4(), uuid4()
    wpe_id, source_period = "40", ctx.period
    imported_identity = getattr(ctx, "import_identity", None)
    if imported_identity:
        journal = UUID(imported_identity["source_journal_guid"])
        source_period = UUID(imported_identity["source_period_guid"])
        slot_identity = imported_identity["slots"][row["source_slot_id"]]
        wpe_id, wpe = slot_identity["source_wpe_id"], UUID(slot_identity["source_wpe_guid"])
    binding = {
        "source_journal_guid": str(journal),
        "source_period_guid": str(source_period),
        "source_slots": {
            row["source_slot_id"]: {
                "wpe_id": wpe_id,
                "wpe_guid": str(wpe),
                "academic_group_guid": str(group_guid),
            }
        },
        "offering_id": str(ctx.offering_id),
        "period_id": str(ctx.period),
        "version": current["version"],
        "kind": current["kind"],
        "discriminator": 664,
        "discipline": current["discipline"],
        "period": current["period"],
        "student_ids": {"20": str(ctx.student_id)},
        "student_groups": {"20": ctx.group},
        "source_utc_offset_minutes": 180,
        "mark_values": {"30": row["final_mark"]} if row["final_mark"] is not None else {},
        "rating_part_number": 1,
        "rating_divisor": "100",
        "total_divisor": "100",
    }
    record = {
        "discriminator": 664,
        "source_status": target,
        "source_signature_confirmed": target in {"readyClose", "closed"},
        "number_p": current["number"],
        "formingdate_p": None,
        "fixationdate_p": fixed_at,
        "closedate_p": None,
        "slots": [
            {
                "slot_id": row["source_slot_id"],
                "student_id": "20",
                "identity_paths": [
                    {
                        "student_id": "20",
                        "student_guid": str(ctx.student_id),
                        "wpe_id": wpe_id,
                        "wpe_guid": str(wpe),
                        "journal_guid": str(journal),
                        "period_guid": str(source_period),
                        "academic_group_id": ctx.group,
                        "academic_group_guid": str(group_guid),
                    }
                ],
                "ratings": [
                    {
                        "part_number": 1,
                        "rating": str(Decimal(row["current_rating"]) * 100)
                        if row["current_rating"] is not None
                        else None,
                        "admitted": row["admitted"],
                    }
                ],
                "marks": [
                    {
                        "value_id": "30",
                        "final_points": [
                            str(Decimal(str(row["final_points"])) * 100)
                            if row["final_points"] is not None
                            else None
                        ],
                    }
                ]
                if row["final_mark"] is not None
                else [],
            }
        ],
    }
    path = tmp_path / "reader-bindings.json"
    path.write_text(json.dumps({current["source_guid"]: binding}), encoding="utf-8")
    transport = SimpleNamespace(connect=AsyncMock(), fetch=AsyncMock(return_value=[record]))
    app.state.statement_source = TandemStatementSource(transport, str(path))
    return record, binding, path


@pytest.mark.parametrize("conflicting", [False, True])
async def test_unknown_master_stage_after_patch_blocks_statement_and_journal(
    statements_api, tmp_path, conflicting
):
    from test_statement_t11_postgres import state

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    patched = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}
    )
    assert patched.status_code == 200
    source_data = patched.json()
    if conflicting:
        import copy

        source_data = copy.deepcopy(source_data)
        source_data["rows"][0]["final_mark"] = "5"
    record, binding, binding_path = await _install_reader(ctx, tmp_path, source_data, "newUnsupported")
    imported = await prepare(ctx)
    assert imported["source_status"] == "newUnsupported" and imported["workflow_state"] is None
    assert imported["rows"] == patched.json()["rows"]
    before = await state(ctx, first["id"])
    for method, suffix, body in [
        ("PATCH", "", {"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "5"}]}),
        ("POST", "/refresh-rating", {"revision": 1}),
        ("POST", "/submit", {"revision": 1}),
    ]:
        denied = await ctx.client.request(method, path + suffix, json=body)
        assert denied.status_code == 503 and denied.json()["code"] == "statement_state_unavailable"
    journal = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
    )
    assert journal.status_code == 503 and journal.json()["code"] == "statement_state_unavailable"
    assert await state(ctx, first["id"]) == before
    record["source_status"] = "noMark"
    if conflicting:
        import json

        refused = await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(uuid4())},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
        assert refused.status_code == 409
        assert await state(ctx, first["id"]) == before
        binding["mark_values"]["30"] = "4"
        binding_path.write_text(json.dumps({first["source_guid"]: binding}), encoding="utf-8")
    restored = await prepare(ctx)
    assert restored["rows"] == imported["rows"]
    accepted = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "5"}]}
    )
    assert accepted.status_code == 200


@pytest.mark.parametrize("target", ["readyClose", "closed"])
async def test_reader_master_progress_preserves_unobserved_results(rating_world, tmp_path, target):
    from test_statement_t11_postgres import state

    ctx = rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    ctx.source.snapshot.template_id = "technical_v1"
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    changed = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": 6}]}
    )
    assert changed.status_code == 200
    current = changed.json()
    if target == "closed":
        refreshed = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
        assert refreshed.status_code == 200
        current = refreshed.json()
        assert current["rows"][0]["total"] == "5.0"
    before = await state(ctx, first["id"])
    record, binding, binding_path = await _install_reader(
        ctx, tmp_path, current, target, fixed_at=datetime.now(UTC) if target == "readyClose" else None
    )
    imported = await prepare(ctx)
    assert imported["template_id"] == current["template_id"]
    assert imported["rows"] == current["rows"]
    assert imported["source_signature_confirmed"] is True
    after = await state(ctx, first["id"])
    assert after[1][1:] == before[1][1:]
    async with ctx.sessions() as session:
        saved = await session.get(Statement, UUID(first["id"]))
        assert saved.status == ("signed" if target == "readyClose" else "closed")
        assert saved.local_pending is False
    repeated = await prepare(ctx)
    assert repeated["rows"] == imported["rows"]
    assert repeated["workflow_revision"] == imported["workflow_revision"]
    assert (await state(ctx, first["id"]))[1] == after[1]
    for method, suffix in [("PATCH", ""), ("POST", "/refresh-rating"), ("POST", "/submit")]:
        body = {"revision": 1}
        if method == "PATCH":
            body["rows"] = [{"source_slot_id": "10", "final_mark": "4"}]
        denied = await ctx.client.request(method, path + suffix, json=body)
        assert denied.status_code == 403 and denied.json()["code"] == "statement_closed"
    journal = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
    )
    assert journal.status_code == 403
    import json

    for field in ["final_mark", "final_points"]:
        mark = record["slots"][0]["marks"][0]
        previous_mark = binding["mark_values"]["30"]
        previous_points = mark["final_points"]
        if field == "final_mark":
            binding["mark_values"]["30"] = "4"
            binding_path.write_text(json.dumps({first["source_guid"]: binding}), encoding="utf-8")
        else:
            mark["final_points"] = ["500"]
        conflict = await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(uuid4())},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
        assert conflict.status_code == 409
        assert (await state(ctx, first["id"]))[1] == after[1]
        binding["mark_values"]["30"] = previous_mark
        binding_path.write_text(json.dumps({first["source_guid"]: binding}), encoding="utf-8")
        mark["final_points"] = previous_points
    if target == "closed":
        app.state.statement_source = ctx.source
        ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"source_guid": uuid4()}, deep=True)
        peer = await prepare(ctx)
        denied = await ctx.client.patch(
            f"/api/v1/statements/{peer['id']}",
            json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]},
        )
        assert denied.status_code == 403 and denied.json()["code"] == "statement_closed"


@pytest.mark.parametrize("points", [0, None])
async def test_changed_calculated_control_requires_explicit_refresh(rating_world, tmp_path, points):
    from test_statement_t11_postgres import state

    ctx = rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    app.state.statement_files = LocalStatementFiles(tmp_path / "stale-files")
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": 6}]}
        )
    ).status_code == 200
    computed = (await ctx.client.post(path + "/refresh-rating", json={"revision": 1})).json()
    assert computed["rows"][0]["calculation_state"] == "calculated"
    changed = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": points}]}
    )
    assert changed.status_code == 200
    row = changed.json()["rows"][0]
    assert row["calculation_state"] == "stale" and row["total"] is None and row["final_mark"] is None
    archived = await ctx.client.get(path + f"/versions/{computed['workflow_revision']}")
    assert archived.json()["rows"] == computed["rows"]
    before = await state(ctx, first["id"])
    refused = await ctx.client.post(path + "/submit", json={"revision": 1})
    assert refused.status_code == 409 and refused.json()["code"] == "statement_calculation_stale"
    assert await state(ctx, first["id"]) == before
    refresh = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    if points is None:
        assert refresh.status_code == 503
        assert await state(ctx, first["id"]) == before
        assert (
            await ctx.client.patch(
                path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": 6}]}
            )
        ).status_code == 200
        refresh = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    assert refresh.status_code == 200
    assert refresh.json()["rows"][0]["calculation_state"] == "calculated"
    if points == 0:
        assert refresh.json()["rows"][0]["total"] == "2.0" and refresh.json()["rows"][0]["final_mark"] == "2"
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200


@pytest.mark.parametrize("points", [0, None])
async def test_manual_results_do_not_require_calculation(statements_api, points):
    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    filled = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": points}]}
    )
    assert filled.status_code == 200 and filled.json()["rows"][0]["calculation_state"] == "manual"
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200


@pytest.mark.parametrize("action", ["return", "reopen"])
async def test_unknown_master_stage_keeps_pending_office_revision_blocked(statements_api, tmp_path, action):
    from test_statement_t11_postgres import state

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    local = await ctx.client.post(path + "/submit", json={"revision": 1})
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    if action == "reopen":
        assert (await ctx.client.post(path + "/sign", json={"revision": 1})).status_code == 200
        local = await ctx.client.post(path + "/close", json={"revision": 1})
    revised = await ctx.client.post(
        path + "/" + action,
        json={
            "revision": 1,
            "workflow_revision": local.json()["workflow_revision"],
            "reason": "Исправление учебных результатов",
        },
    )
    assert revised.status_code == 200
    record, _, _ = await _install_reader(ctx, tmp_path, revised.json(), "newUnsupported")
    held = await prepare(ctx)
    assert held["workflow_state"] is None and held["rows"] == revised.json()["rows"]
    before = await state(ctx, first["id"])
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}
        )
    ).status_code == 503
    record["closedate_p"] = datetime.now(UTC)
    unknown_closed = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    assert unknown_closed.status_code == 409
    assert await state(ctx, first["id"]) == before
    record["closedate_p"] = None
    record["source_status"] = "closed"
    stale = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    assert stale.status_code == 409
    assert await state(ctx, first["id"]) == before
    record["source_status"] = "noMark"
    await prepare(ctx)
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}
        )
    ).status_code == 200


@pytest.mark.parametrize("target", ["readyClose", "closed"])
@pytest.mark.parametrize("stage", ["draft", "formed", "signed"])
async def test_integer_wire_rating_preserves_decimal_results(rating_world, tmp_path, target, stage):
    from test_statement_t11_postgres import state

    from app.models.journal import Attendance, Grade

    ctx = rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    async with ctx.sessions.begin() as session:
        await session.execute(update(Grade).where(Grade.offering_id == ctx.offering_id).values(value="5"))
        await session.execute(
            update(Attendance).where(Attendance.lesson_id == rating_world.lessons[1]).values(status="present")
        )
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": 6}]}
        )
    ).status_code == 200
    computed = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    assert computed.status_code == 200, computed.text
    current = computed.json()
    assert current["rows"][0]["current_rating"] == "6.0"
    assert current["rows"][0]["total"] == "9.0"
    if stage in {"formed", "signed"}:
        current = (await ctx.client.post(path + "/submit", json={"revision": 1})).json()
    if stage == "signed":
        current = (await ctx.client.post(path + "/sign", json={"revision": 1})).json()
    before = await state(ctx, first["id"])
    wire, _, _ = await _install_reader(
        ctx,
        tmp_path,
        current,
        target,
        fixed_at=datetime.fromisoformat(current["fixed_at"]) if current["fixed_at"] else datetime.now(UTC),
    )
    wire["slots"][0]["ratings"][0]["rating"] = "600"
    imported = await prepare(ctx)
    assert imported["rows"] == current["rows"]
    async with ctx.sessions() as session:
        saved = await session.get(Statement, UUID(first["id"]))
        assert saved.status == ("signed" if target == "readyClose" else "closed")
    after = await state(ctx, first["id"])
    assert after[1][1:] == before[1][1:]
    repeated = await prepare(ctx)
    assert repeated["workflow_revision"] == imported["workflow_revision"]
    assert repeated["rows"] == current["rows"]
    assert (await state(ctx, first["id"]))[1] == after[1]
    denied = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": 0}]}
    )
    assert denied.status_code == 403
    for rating in ["601", None]:
        wire["slots"][0]["ratings"][0]["rating"] = rating
        baseline = await state(ctx, first["id"])
        conflict = await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(uuid4())},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
        assert conflict.status_code == 409, conflict.text
        assert await state(ctx, first["id"]) == baseline


@pytest.mark.parametrize("source_status", ["newUnsupported", "noMark"])
@pytest.mark.parametrize("local_pending", [False, True])
async def test_observed_closing_date_blocks_neighbor_draft(statements_api, source_status, local_pending):
    from test_statement_t11_postgres import state

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    original = ctx.source.snapshot.model_copy(deep=True)
    path = f"/api/v1/statements/{first['id']}"
    if local_pending:
        first = (
            await ctx.client.patch(
                path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}
            )
        ).json()
        original.rows[0].final_mark = "4"
    ctx.source.snapshot = original.model_copy(update={"source_guid": uuid4()}, deep=True)
    peer = await prepare(ctx)
    ctx.source.snapshot = original.model_copy(
        update={"source_status": source_status, "closed_at": datetime.now(UTC)}, deep=True
    )
    before = await state(ctx, first["id"])
    imported = await prepare(ctx)
    assert imported["closed_at"] is not None and imported["rows"] == first["rows"]
    async with ctx.sessions() as session:
        repo = StatementRepository(session)
        assert await repo.period_closed(ctx.offering_id, ctx.period)
    after = await state(ctx, first["id"])
    assert after[1][1:] == before[1][1:]
    for method, suffix, body in [
        ("PATCH", "", {"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}),
        ("POST", "/refresh-rating", {"revision": 1}),
    ]:
        refused = await ctx.client.request(method, f"/api/v1/statements/{peer['id']}" + suffix, json=body)
        assert refused.status_code == 403 and refused.json()["code"] == "statement_closed"
    assert await state(ctx, first["id"]) == after
    ctx.source.snapshot.closed_at = None
    if source_status == "newUnsupported":
        repeated = await prepare(ctx)
        assert repeated["closed_at"] == imported["closed_at"]
        assert repeated["workflow_revision"] == imported["workflow_revision"]
        assert (await state(ctx, first["id"]))[1] == after[1]
    else:
        refused = await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(uuid4())},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
        assert refused.status_code == 409
        assert await state(ctx, first["id"]) == after


@pytest.mark.parametrize("field,stage", [("fixed_at", "formed"), ("signed_at", "signed")])
@pytest.mark.parametrize("local_pending", [False, True])
async def test_unknown_stage_preserves_observed_stronger_dates(statements_api, field, stage, local_pending):
    from test_statement_t11_postgres import state

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    if local_pending:
        assert (
            await ctx.client.patch(
                f"/api/v1/statements/{first['id']}",
                json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "5"}]},
            )
        ).status_code == 200
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={
            "source_status": "newUnsupported",
            field: datetime.now(UTC),
            "signature_observed": field == "signed_at",
        }
    )
    before = await state(ctx, first["id"])
    imported = await prepare(ctx)
    assert imported[field] is not None and imported["rows"] == first["rows"]
    async with ctx.sessions() as session:
        record = await session.get(Statement, UUID(first["id"]))
        assert record.status == stage
    assert (await state(ctx, first["id"]))[1][1:] == before[1][1:]
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={field: None, "signature_observed": False})
    repeated = await prepare(ctx)
    assert repeated[field] == imported[field]


@pytest.mark.parametrize(
    "decision,expected", [("offering", 403), ("group", 403), ("unavailable", 503), ("allow", 409)]
)
async def test_methodist_repeat_close_requires_current_special_grant(statements_api, decision, expected):
    from test_statement_t11_postgres import state

    ctx = statements_api
    ctx.source.snapshot.closed_at = datetime.now(UTC)
    first = await prepare(ctx)
    before = await state(ctx, first["id"])
    ctx.user["current"] = User(str(ctx.outsider), "test", ("methodist",))

    async def grant(user, resource, identifier, action):
        if action == "statement_close":
            if decision == "unavailable":
                raise OSError("synthetic_access_failure")
            return resource != decision
        return True

    ctx.provider.has_access.reset_mock()
    ctx.provider.has_access.side_effect = grant
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/close", json={"revision": 1})
    assert response.status_code == expected, response.text
    assert (
        response.json()["code"]
        == {403: "insufficient_scope", 503: "access_unavailable", 409: "statement_already_closed"}[expected]
    )
    calls = [
        call.args for call in ctx.provider.has_access.await_args_list if call.args[3] == "statement_close"
    ]
    assert calls and calls[0][1] == "offering"
    if decision in {"group", "allow"}:
        assert [call[1] for call in calls] == ["offering", "group"]
    assert await state(ctx, first["id"]) == before


@pytest.mark.parametrize("stage", ["formed", "signed"])
async def test_reopened_revision_rejects_stale_closure_after_new_fixation(statements_api, stage):
    from datetime import timedelta

    from sqlalchemy import func
    from test_statement_t11_postgres import state

    from app.models.statement_support import StatementImportRequest

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    now = datetime.now(UTC)
    old = ctx.source.snapshot.model_copy(
        update={
            "source_status": "closed",
            "fixed_at": now - timedelta(days=7),
            "closed_at": now - timedelta(days=5),
        },
        deep=True,
    )
    ctx.source.snapshot = old
    first = await prepare(ctx)
    ctx.source.snapshot = old.model_copy(
        update={"source_guid": uuid4(), "source_status": "draft", "fixed_at": None, "closed_at": None},
        deep=True,
    )
    peer = await prepare(ctx)
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    path = f"/api/v1/statements/{first['id']}"
    reopened = await ctx.client.post(
        path + "/reopen",
        json={
            "revision": 1,
            "workflow_revision": first["workflow_revision"],
            "reason": "Открытие новой редакции периода",
        },
    )
    assert reopened.status_code == 200, reopened.text
    submitted = await ctx.client.post(path + "/submit", json={"revision": 1})
    assert submitted.status_code == 200, submitted.text
    local = submitted.json()
    if stage == "signed":
        signed = await ctx.client.post(path + "/sign", json={"revision": 1})
        assert signed.status_code == 200, signed.text
        local = signed.json()

    async def snapshot_state():
        async with ctx.sessions() as session:
            row = await session.get(Statement, UUID(first["id"]))
            extra = (
                row.period_generation,
                row.local_pending,
                row.pending_workflow_action,
                await session.scalar(select(func.count()).select_from(StatementRevision)),
                await session.scalar(select(func.count()).select_from(StatementImportRequest)),
                await StatementRepository(session).generation(ctx.offering_id, ctx.period),
                await StatementRepository(session).period_closed(ctx.offering_id, ctx.period),
            )
        return await state(ctx, first["id"]), extra

    baseline = await snapshot_state()
    assert baseline[1][0] == 2 and baseline[1][2] == "reopen" and baseline[1][-1] is False
    for status in ["closed", "newUnsupported"]:
        ctx.source.snapshot = old.model_copy(update={"source_status": status}, deep=True)
        denied = await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(uuid4())},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
        assert denied.status_code == 409, denied.text
        assert await snapshot_state() == baseline
    editable = await ctx.client.patch(
        f"/api/v1/statements/{peer['id']}",
        json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]},
    )
    assert editable.status_code == 200, editable.text
    fixed_at = datetime.fromisoformat(local["fixed_at"])
    ctx.source.snapshot = old.model_copy(
        update={"source_status": "fixDocument", "fixed_at": fixed_at, "closed_at": None}, deep=True
    )
    confirmation = await prepare(ctx)
    assert confirmation["fixed_at"] == local["fixed_at"] and confirmation["rows"] == local["rows"]
    if stage == "signed":
        ctx.source.snapshot = ctx.source.snapshot.model_copy(
            update={"source_status": "readyClose", "source_signature_confirmed": True}
        )
        await prepare(ctx)
    async with ctx.sessions() as session:
        row = await session.get(Statement, UUID(first["id"]))
        assert row.local_pending is False and row.pending_workflow_action is None
    acknowledged = await snapshot_state()
    for status in ["closed", "newUnsupported"]:
        ctx.source.snapshot = old.model_copy(update={"source_status": status}, deep=True)
        denied = await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(uuid4())},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
        assert denied.status_code == 409 and await snapshot_state() == acknowledged
    assert (
        await ctx.client.patch(
            f"/api/v1/statements/{peer['id']}",
            json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "5"}]},
        )
    ).status_code == 200
    before_closing = await snapshot_state()
    ctx.source.snapshot = old.model_copy(
        update={
            "source_status": "closed",
            "fixed_at": fixed_at,
            "closed_at": datetime.now(UTC),
            "source_signature_confirmed": True,
        },
        deep=True,
    )
    closed = await prepare(ctx)
    assert closed["rows"] == local["rows"] and closed["closed_at"] is not None
    async with ctx.sessions() as session:
        assert await StatementRepository(session).period_closed(ctx.offering_id, ctx.period)
        assert (await session.get(Statement, UUID(first["id"]))).period_generation == 2
    blocked = await ctx.client.patch(
        f"/api/v1/statements/{peer['id']}",
        json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]},
    )
    assert blocked.status_code == 403 and blocked.json()["code"] == "statement_closed"
    after = await snapshot_state()
    assert after[0][1][1:] == before_closing[0][1][1:]


async def test_statement_nul_inputs_fail_before_sql_and_without_side_effects(statements_api):
    from sqlalchemy import event
    from test_statement_t11_postgres import state

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    before = await state(ctx, first["id"])
    captured = []

    def capture(conn, cursor, sql, parameters, context, executemany):
        captured.append(sql)

    event.listen(ctx.engine.sync_engine, "before_cursor_execute", capture)
    try:
        responses = [await ctx.client.get("/api/v1/statements", params={"source_status": "a\x00b"})]
        path = f"/api/v1/statements/{first['id']}"
        for method, suffix in [
            ("PATCH", ""),
            ("POST", "/submit"),
            ("POST", "/sign"),
            ("POST", "/close"),
            ("POST", "/refresh-rating"),
        ]:
            responses.append(
                await ctx.client.request(method, path + suffix, json={"revision": 1, "reason": "a\x00b"})
            )
        assert all(r.status_code == 400 and r.json()["code"] == "validation_error" for r in responses)
        assert captured == []
    finally:
        event.remove(ctx.engine.sync_engine, "before_cursor_execute", capture)
    assert await state(ctx, first["id"]) == before
    assert (await ctx.client.get("/api/v1/statements")).status_code == 200
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200


@pytest.mark.parametrize("revision", [-2147483649, -1, 0, 2147483648, 10**100, 2147483647, 1])
async def test_archive_revision_boundaries_with_working_files(statements_api, tmp_path, revision):
    from sqlalchemy import func
    from test_statement_t11_postgres import state

    from app.models.statement_support import StatementFile

    ctx = statements_api
    app.state.statement_files = LocalStatementFiles(tmp_path / "archive-files")
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    assert (
        await ctx.client.patch(
            path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}
        )
    ).status_code == 200
    before = await state(ctx, first["id"])
    expected = 400 if not 1 <= revision <= 2147483647 else (200 if revision == 1 else 404)
    for suffix in ["", "/pdf", "/excel"]:
        response = await ctx.client.get(path + f"/versions/{revision}" + suffix)
        assert response.status_code == expected, response.text
        if expected in {400, 404}:
            assert response.json()["code"] == (
                "validation_error" if expected == 400 else "statement_version_not_found"
            )
        elif suffix:
            assert response.content.startswith(b"%PDF-" if suffix == "/pdf" else b"PK")
        else:
            assert response.json()["rows"] == first["rows"]
    for extension in ["pdf", "xlsx"]:
        response = await ctx.client.post(
            path + "/exports", json={"format": extension, "workflow_revision": revision}
        )
        assert response.status_code == (201 if expected == 200 else expected), response.text
        if expected in {400, 404}:
            assert response.json()["code"] == (
                "validation_error" if expected == 400 else "statement_version_not_found"
            )
        else:
            exported = await ctx.client.get(response.json()["download_url"])
            assert exported.status_code == 200 and exported.content.startswith(
                b"%PDF-" if extension == "pdf" else b"PK"
            )
    assert await state(ctx, first["id"]) == before
    async with ctx.sessions() as session:
        count = await session.scalar(select(func.count()).select_from(StatementFile))
        assert count == (2 if expected == 200 else 0)


@pytest.mark.parametrize(
    "initial,following",
    [
        (initial, (decision,))
        for initial in ["fixDocument", "readyClose", "closed"]
        for decision in ["return", "annul", "reopen"]
    ]
    + [("closed", ("return", "annul", "reopen"))],
)
@pytest.mark.parametrize("confirmed_draft", [False, True])
async def test_all_cancelled_office_revisions_remain_rejected(
    statements_api, initial, following, confirmed_draft
):
    from datetime import timedelta, timezone

    from test_statement_t11_postgres import state

    from app.models.statement_support import StatementImportRequest
    from app.schemas.statements import SourceStatement

    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    now = datetime.now(UTC)
    original = ctx.source.snapshot.model_copy(
        update={
            "source_status": initial,
            "fixed_at": now - timedelta(days=7),
            "closed_at": now - timedelta(days=5) if initial == "closed" else None,
            "source_signature_confirmed": initial == "readyClose",
        },
        deep=True,
    )
    ctx.source.snapshot = original
    current = await prepare(ctx)
    path = f"/api/v1/statements/{current['id']}"
    cancelled = [original.model_copy(deep=True)]

    async def revise(action):
        nonlocal current
        response = await ctx.client.post(
            path + "/" + action,
            json={
                "revision": current["version"],
                "workflow_revision": current["workflow_revision"],
                "reason": "Исправление результатов в новой редакции",
            },
        )
        assert response.status_code == 200, response.text
        current = response.json()
        assert current["workflow_state"] == "draft"

    await revise({"fixDocument": "return", "readyClose": "annul", "closed": "reopen"}[initial])
    for action in following:
        current = (await ctx.client.post(path + "/submit", json={"revision": 1})).json()
        if action in {"annul", "reopen"}:
            current = (await ctx.client.post(path + "/sign", json={"revision": 1})).json()
        if action == "reopen":
            current = (await ctx.client.post(path + "/close", json={"revision": 1})).json()
        assert (
            current["workflow_state"] == {"return": "formed", "annul": "signed", "reopen": "closed"}[action]
        )
        cancelled.append(
            SourceStatement.model_validate(
                {key: value for key, value in current.items() if key not in {"id", "imported_at"}}
            ).model_copy(
                update={
                    "source_status": {"return": "fixDocument", "annul": "readyClose", "reopen": "closed"}[
                        action
                    ],
                    "workflow_state": None,
                    "signature_observed": True,
                }
            )
        )
        await revise(action)
    # Разные ISO-записи одного момента не создают новую предметную редакцию.
    async with ctx.sessions.begin() as session:
        archives = list(
            await session.scalars(
                select(StatementRevision).where(StatementRevision.statement_id == UUID(current["id"]))
            )
        )
        for archive in archives:
            payload = dict(archive.snapshot)
            for field in ["fixed_at", "signed_at", "closed_at"]:
                if payload[field] is not None:
                    value = datetime.fromisoformat(payload[field])
                    payload[field] = (
                        value.astimezone(timezone(timedelta(hours=3))).isoformat()
                        if initial == "closed"
                        else value.isoformat()
                    )
            archive.snapshot = payload
    draft = original.model_copy(
        update={
            "source_status": "noMark",
            "workflow_state": None,
            "fixed_at": None,
            "closed_at": None,
            "source_signature_confirmed": False,
        },
        deep=True,
    )
    if confirmed_draft:
        ctx.source.snapshot = draft
        current = await prepare(ctx)
    ctx.source.snapshot = draft.model_copy(update={"source_guid": uuid4()}, deep=True)
    peer = await prepare(ctx)

    async def snapshot_state():
        async with ctx.sessions() as session:
            record = await session.get(Statement, UUID(current["id"]))
            repo = StatementRepository(session)
            metadata = (
                record.status,
                record.period_generation,
                record.local_pending,
                record.pending_workflow_action,
                await repo.generation(ctx.offering_id, ctx.period),
                await repo.period_closed(ctx.offering_id, ctx.period),
            )
            archives = [
                (r.revision, r.snapshot, r.action, r.reason, r.created_at)
                for r in await session.scalars(
                    select(StatementRevision)
                    .where(StatementRevision.statement_id == record.id)
                    .order_by(StatementRevision.revision)
                )
            ]
            reservations = list(await session.scalars(select(StatementImportRequest.key)))
        return await state(ctx, current["id"]), metadata, archives, set(reservations)

    before = await snapshot_state()
    assert before[1][0] == "draft" and before[1][-1] is False
    assert before[1][2] is not confirmed_draft
    for obsolete in cancelled:
        for source_status in [obsolete.source_status, "newUnsupported"]:
            ctx.source.snapshot = obsolete.model_copy(update={"source_status": source_status}, deep=True)
            response = await ctx.client.post(
                "/api/v1/statements",
                headers={"Idempotency-Key": str(uuid4())},
                json={"source_guid": str(original.source_guid), "revision": 1},
            )
            assert response.status_code == 409, response.text
            assert response.json()["code"] == "statement_sync_conflict"
            assert await snapshot_state() == before
    grade = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
    )
    assert grade.status_code == 200, grade.text
    changed = await ctx.client.patch(
        f"/api/v1/statements/{peer['id']}",
        json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]},
    )
    assert changed.status_code == 200, changed.text
    before_progress = await snapshot_state()
    fixed_at = datetime.now(UTC)
    ctx.source.snapshot = draft.model_copy(
        update={"source_status": "fixDocument", "fixed_at": fixed_at}, deep=True
    )
    actual = await prepare(ctx)
    assert actual["fixed_at"] is not None and actual["rows"] == current["rows"]
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={"source_status": "closed", "closed_at": datetime.now(UTC)}, deep=True
    )
    closed = await prepare(ctx)
    assert closed["closed_at"] is not None and closed["rows"] == current["rows"]
    after = await snapshot_state()
    assert after[1][1] == before_progress[1][1] and after[1][-1] is True
    assert after[0][1][1:] == before_progress[0][1][1:]
    blocked = await ctx.client.patch(
        f"/api/v1/statements/{peer['id']}",
        json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "5"}]},
    )
    assert blocked.status_code == 403 and blocked.json()["code"] == "statement_closed"
    blocked_grade = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={"items": [{"student_id": str(ctx.student_id), "value": "4", "grade_type": "current"}]},
    )
    assert blocked_grade.status_code == 403 and blocked_grade.json()["code"] == "statement_closed"
    assert await snapshot_state() == after


@pytest.mark.parametrize("stage", ["fixDocument", "readyClose"])
async def test_cancelled_history_does_not_cancel_independent_document(statements_api, stage):
    from datetime import timedelta

    from test_statement_t11_postgres import state

    ctx = statements_api
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={
            "source_status": stage,
            "fixed_at": datetime.now(UTC) - timedelta(days=7),
            "source_signature_confirmed": stage == "readyClose",
        },
        deep=True,
    )
    source = ctx.source.snapshot.model_copy(deep=True)
    first = await prepare(ctx)
    response = await ctx.client.post(
        f"/api/v1/statements/{first['id']}/" + ("return" if stage == "fixDocument" else "annul"),
        json={
            "revision": 1,
            "workflow_revision": first["workflow_revision"],
            "reason": "Исправление результатов ведомости",
        },
    )
    assert response.status_code == 200, response.text
    ctx.source.snapshot = source.model_copy(update={"source_guid": uuid4()}, deep=True)
    independent = await prepare(ctx)
    repeated = await prepare(ctx)
    assert repeated["workflow_revision"] == independent["workflow_revision"]
    before = await state(ctx, independent["id"])
    rejected = await ctx.client.patch(
        f"/api/v1/statements/{independent['id']}",
        json={"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]},
    )
    assert rejected.status_code == 403
    grade = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        headers={"Idempotency-Key": str(uuid4())},
        json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
    )
    assert grade.status_code == 403 and grade.json()["code"] == "statement_closed"
    assert await state(ctx, independent["id"]) == before


async def _master_boundary_state(ctx):
    from sqlalchemy import func

    from app.models.journal import AuditRecord
    from app.models.statement_support import StatementImportRequest
    from app.models.tandem_outbox import TandemOutbox
    from app.repositories.statement_repository import statement_snapshot

    async with ctx.sessions() as session:
        rows = [
            statement_snapshot(record).model_dump(mode="json")
            for record in await session.scalars(
                select(Statement).where(Statement.offering_id == ctx.offering_id).order_by(Statement.id)
            )
        ]
        counts = tuple(
            [
                await session.scalar(select(func.count()).select_from(model))
                for model in [
                    StatementRevision,
                    AuditRecord,
                    StatementEvent,
                    TandemOutbox,
                    StatementImportRequest,
                ]
            ]
        )
    return rows, counts


async def test_master_integer_maximum_and_request_overflow_are_atomic(statements_api, tmp_path):
    from app.schemas.statements import SourceStatement

    ctx = statements_api
    ctx.source.snapshot = SourceStatement.model_validate(
        ctx.source.snapshot.model_dump() | {"version": 2147483647}
    )
    await _install_reader(ctx, tmp_path, ctx.source.snapshot.model_dump(mode="json"), "noMark")
    maximum = await prepare(ctx)
    assert maximum["version"] == 2147483647
    listed = await ctx.client.get("/api/v1/statements")
    assert listed.status_code == 200 and listed.json()["items"][0]["version"] == 2147483647
    async with ctx.sessions() as session:
        assert (await session.get(Statement, UUID(maximum["id"]))).version == 2147483647
    before = await _master_boundary_state(ctx)
    path = f"/api/v1/statements/{maximum['id']}"
    key = str(uuid4())
    for method, suffix, body in [
        ("POST", "/api/v1/statements", {"source_guid": maximum["source_guid"], "revision": 2147483648}),
        ("PATCH", path, {"revision": 2147483648}),
        ("POST", path + "/submit", {"revision": 2147483648}),
        (
            "POST",
            path + "/return",
            {"revision": 2147483648, "workflow_revision": 1, "reason": "Исправление результатов"},
        ),
    ]:
        response = await ctx.client.request(method, suffix, headers={"Idempotency-Key": key}, json=body)
        assert response.status_code == 400 and response.json()["code"] == "validation_error"
        assert await _master_boundary_state(ctx) == before
    mismatch = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": key},
        json={"source_guid": maximum["source_guid"], "revision": 2147483646},
    )
    assert mismatch.status_code == 409 and mismatch.json()["code"] == "statement_revision_conflict"
    assert await _master_boundary_state(ctx) == before
    app.state.statement_source = ctx.source
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"version": 2147483648})
    invalid = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": key},
        json={"source_guid": maximum["source_guid"], "revision": 2147483647},
    )
    assert invalid.status_code == 503 and invalid.json()["code"] == "statement_source_invalid"
    assert await _master_boundary_state(ctx) == before
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"version": 2147483647})
    assert (await prepare(ctx, key=key))["id"] == maximum["id"]


async def test_overflow_binding_precheck_and_http_rollback_with_key_reuse(statements_api, tmp_path):
    import asyncio
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    ctx = statements_api
    first = await prepare(ctx)
    _, binding, path = await _install_reader(ctx, tmp_path, first, "noMark")
    binding["version"] = 2147483648
    path.write_text(json.dumps({first["source_guid"]: binding}), encoding="utf-8")
    before = await _master_boundary_state(ctx)
    key = str(uuid4())
    rejected = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": key},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    assert rejected.status_code == 503 and rejected.json()["code"] == "statement_mapping_unavailable"
    app.state.statement_source._client.connect.assert_not_awaited()
    assert await _master_boundary_state(ctx) == before
    environment = os.environ.copy() | {
        "APP_ENV": "dev",
        "LKS_DB_DSN": os.environ["LKS_STATEMENTS_TEST_DSN"],
        "STATEMENT_BINDINGS_FILE": str(path),
        "TANDEM_DB_DSN": "",
    }
    checked = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "scripts.check_statement_bindings", "--source-guid", first["source_guid"]],
        cwd=Path(__file__).parents[2],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert checked.returncode == 1
    assert json.loads(checked.stdout) == {"valid": False, "code": "statement_mapping_unavailable"}
    assert await _master_boundary_state(ctx) == before
    binding["version"] = 1
    path.write_text(json.dumps({first["source_guid"]: binding}), encoding="utf-8")
    recovered = await prepare(ctx, key=key)
    assert recovered["id"] == first["id"] and recovered["version"] == 1


async def test_overflow_rating_binding_does_not_partially_update(rating_world):
    import json

    ctx = rating_world.ctx
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}/refresh-rating"
    rating_world.manifest["statement_version"] = 2147483648
    rating_world.file.write_text(json.dumps({first["source_guid"]: rating_world.manifest}), encoding="utf-8")
    before = await _master_boundary_state(ctx)
    rejected = await ctx.client.post(path, json={"revision": 1})
    assert rejected.status_code == 503 and rejected.json()["code"] == "statement_rating_mapping_unavailable"
    assert await _master_boundary_state(ctx) == before
    rating_world.manifest["statement_version"] = 1
    rating_world.file.write_text(json.dumps({first["source_guid"]: rating_world.manifest}), encoding="utf-8")
    accepted = await ctx.client.post(path, json={"revision": 1})
    assert accepted.status_code == 200, accepted.text
