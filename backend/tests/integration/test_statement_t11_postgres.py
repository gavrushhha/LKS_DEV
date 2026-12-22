"""Регрессии интеграции ведомостей после подключения общей реализации БРС."""

import asyncio
import json
import os
import sys
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_brs_summary_postgres import MetadataSource
from test_gradebook_progress_postgres import redis_cache as redis_cache
from test_statements_postgres import ExplicitTestPolicy, prepare
from test_statements_postgres import statements_api as _statements_api

from app.core.deps import User
from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT
from app.domain.statement_identity import statement_identity_digest
from app.events.types import GRADEBOOK_UPDATED
from app.integrations.access import AccessClient
from app.integrations.statement_contracts import StatementDecision
from app.main import app
from app.models.gradebook import GradebookEntry, GradebookJournalPlan, TranscriptSnapshot
from app.models.grading_rules import GradingRuleSnapshot, GradingStudentSource
from app.models.journal import Attendance, AuditRecord, Grade, JournalStudent, Lesson, Offering, Statement
from app.models.outbox import OutboxEvent
from app.models.statement_support import StatementEvent, StatementImportRequest, StatementRevision
from app.models.tandem_outbox import TandemOutbox
from app.repositories.gradebook_repository import GradebookRepository
from app.repositories.statement_repository import statement_snapshot
from app.schemas.statements import SourceStatement
from app.services.grading_rule_import import GradingRuleImporter
from app.services.statement_policy import StatementWorkflowPolicy
from app.services.statement_rating import TandemStatementRating
from app.source.tandem.grading_rules import GradingRuleSource
from app.source.tandem.statement_reader import TandemStatementSource

statements_api = _statements_api
pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


async def state(ctx, statement_id):
    """Прочитать снимок и объёмы атомарных хранилищ до/после отвергнутого перехода."""
    async with ctx.sessions() as session:
        record = await session.get(Statement, UUID(statement_id))
        counts = tuple(
            [
                await session.scalar(select(func.count()).select_from(table))
                for table in (AuditRecord, StatementEvent, TandemOutbox)
            ]
        )
        return statement_snapshot(record).model_dump(), counts


async def sync_gradebook(mapping, env, data, *, error=None):
    """Запустить штатную команду наполнения зачётки с проверенной картой."""
    mapping.write_text(json.dumps(data), encoding="utf-8")
    process = await asyncio.create_subprocess_exec(  # noqa: S603
        sys.executable,
        "-m",
        "scripts.sync_gradebook",
        "--mapping",
        str(mapping),
        cwd=BACKEND,
        env=env,
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=30)
    if error is None:
        assert process.returncode == 0, stdout.decode()
        assert json.loads(stdout) == {"synced": True, "students": 1}
    else:
        assert process.returncode == 1
        assert json.loads(stdout) == {"synced": False, "code": error}


@pytest.mark.parametrize(
    "mutation",
    [
        "closed_at",
        "source_status",
        "version",
        "source_guid",
        "slot",
        "student",
        "group",
        "name",
        "kind",
        "unfixed_close",
    ],
)
async def test_mutable_policy_cannot_rewrite_original_baseline(statements_api, mutation):
    ctx = statements_api
    first = await prepare(ctx)
    before = await state(ctx, first["id"])
    action = "close" if mutation == "unfixed_close" else "sign"
    if action == "close":
        ctx.user["current"] = User(str(ctx.outsider), "test", ("admin",))

    async def apply(user, current, action, data):
        if mutation == "unfixed_close":
            current.fixed_at = datetime.now(UTC)
            current.closed_at = datetime.now(UTC)
        elif mutation == "closed_at":
            current.closed_at = datetime.now(UTC)
        elif mutation == "source_status":
            current.source_status = "closed"
        elif mutation == "version":
            current.version += 1
        elif mutation == "source_guid":
            current.source_guid = uuid4()
        elif mutation == "kind":
            current.kind = "individual"
        else:
            setattr(
                current.rows[0],
                {
                    "slot": "source_slot_id",
                    "student": "student_id",
                    "group": "group_id",
                    "name": "student_name",
                }[mutation],
                uuid4() if mutation == "student" else "подмена",
            )
        return StatementDecision(current)

    app.state.statement_policy = SimpleNamespace(apply=apply)
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/{action}", json={"revision": 1})
    assert response.status_code == 503 and response.json()["code"] == "statement_policy_invalid"
    assert await state(ctx, first["id"]) == before


async def test_close_derives_one_event_and_rejects_false_event(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    before = await state(ctx, first["id"])
    app.state.statement_policy = SimpleNamespace(
        apply=AsyncMock(
            side_effect=lambda user, current, action, data: StatementDecision(
                current.model_copy(update={"fixed_at": datetime.now(UTC)}), "statement.closed"
            )
        )
    )
    path = f"/api/v1/statements/{first['id']}"
    response = await ctx.client.post(path + "/sign", json={"revision": 1})
    assert response.status_code == 503 and response.json()["code"] == "statement_policy_invalid"
    assert await state(ctx, first["id"]) == before
    app.state.statement_policy = ExplicitTestPolicy()
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200
    assert (await ctx.client.post(path + "/sign", json={"revision": 1})).status_code == 200
    ctx.user["current"] = User(str(ctx.outsider), "test", ("admin",))
    app.state.statement_policy = SimpleNamespace(
        apply=AsyncMock(
            side_effect=lambda user, current, action, data: StatementDecision(
                current.model_copy(update={"closed_at": datetime.now(UTC)})
            )
        )
    )
    assert (await ctx.client.post(path + "/close", json={"revision": 1})).status_code == 200
    after = await state(ctx, first["id"])
    assert after[1][0] == before[1][0] + 3 and after[1][1] == before[1][1] + 2
    async with ctx.sessions() as session:
        events = list(
            await session.scalars(
                select(StatementEvent).where(StatementEvent.statement_id == UUID(first["id"]))
            )
        )
        assert [event.event_type for event in events].count("statement.closed") == 1
    assert (await ctx.client.post(path + "/close", json={"revision": 1})).status_code == 409
    assert await state(ctx, first["id"]) == after


@pytest.fixture
async def rating_world(statements_api, tmp_path, monkeypatch, request):
    """Связать реальный импортёр правил, локальные данные и проверяемый manifest строк."""
    ctx = statements_api
    now = datetime.now(UTC)
    async with ctx.sessions.begin() as session:
        offering = await session.get(Offering, ctx.offering_id)
        lessons = [uuid4(), uuid4()]
        session.add_all(
            [
                Lesson(
                    id=id_,
                    offering_id=offering.id,
                    date=date.today(),
                    pair_number=index + 1,
                    lesson_type="practice",
                )
                for index, id_ in enumerate(lessons)
            ]
        )
        await session.flush()
        session.add_all(
            [
                Grade(
                    id=uuid4(),
                    offering_id=offering.id,
                    lesson_id=id_,
                    student_id=ctx.student_id,
                    value="4",
                    grade_type="current",
                    created_by=ctx.actor,
                    created_at=now,
                    updated_at=now,
                )
                for id_ in lessons
            ]
        )
        session.add(
            Attendance(
                id=uuid4(),
                lesson_id=lessons[1],
                student_id=ctx.student_id,
                status="absent",
                absence_valid=False,
            )
        )
        await session.flush()
        source = MetadataSource(offering, *lessons, getattr(request, "param", WEIGHTED_SCRIPT))
        checked = await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            offering.id, source.guid, source.links
        )
        link = await session.get(GradingStudentSource, (offering.id, ctx.student_id))
        manifest = {
            "source_statement_guid": str(ctx.source.snapshot.source_guid),
            "statement_version": 1,
            "offering_id": str(ctx.offering_id),
            "period_id": str(ctx.period),
            "source_journal_guid": str(source.guid),
            "source_period_guid": str(ctx.period),
            "rule_revision": checked.revision,
            "slots": {
                "10": {
                    "student_id": str(ctx.student_id),
                    "group_id": ctx.group,
                    "source_wpe_id": link.source_wpe_id,
                    "source_wpe_guid": str(link.source_wpe_guid),
                    "final_points": 6.0,
                }
            },
        }
    ctx.import_identity = deepcopy(manifest)
    ctx.source.snapshot.source_identity_hash = statement_identity_digest(
        ctx.source.snapshot.source_guid,
        1,
        UUID(manifest["source_journal_guid"]),
        UUID(manifest["source_period_guid"]),
        {
            slot: (
                UUID(row["student_id"]),
                row["group_id"],
                row["source_wpe_id"],
                UUID(row["source_wpe_guid"]),
            )
            for slot, row in manifest["slots"].items()
        },
    )
    file = tmp_path / "rating.json"
    file.write_text(json.dumps({str(ctx.source.snapshot.source_guid): manifest}), encoding="utf-8")
    app.state.statement_rating = TandemStatementRating(str(file))
    app.state.statement_policy = ExplicitTestPolicy()
    return SimpleNamespace(
        ctx=ctx, file=file, manifest=manifest, lessons=lessons, checked=checked, source=source
    )


@pytest.mark.parametrize("rating_world", [WEIGHTED_SCRIPT, AVERAGE_SCRIPT], indirect=True)
async def test_refresh_uses_current_t11_only_after_command(rating_world):
    w, ctx = rating_world, rating_world.ctx
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    response = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    assert response.status_code == 200, response.text
    initial = response.json()
    expected = ("2.4", "5.0", "3") if w.checked.rules.script_hash == WEIGHTED_SCRIPT else ("4.0", "6.0", "5")
    assert initial["version"] == 1
    assert tuple(initial["rows"][0][key] for key in ("current_rating", "total", "final_mark")) == expected
    async with ctx.sessions.begin() as session:
        await session.execute(update(Grade).where(Grade.offering_id == ctx.offering_id).values(value="5"))
        await session.execute(
            update(Attendance).where(Attendance.lesson_id == w.lessons[1]).values(status="present")
        )
    assert (await ctx.client.get(path)).json() == initial
    response = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    assert response.status_code == 200, response.text
    assert response.json()["rows"][0]["current_rating"] != initial["rows"][0]["current_rating"]
    assert response.json()["version"] == 1
    expected = ("6.0", "9.0", "5") if w.checked.rules.script_hash == WEIGHTED_SCRIPT else ("5.0", "6.0", "5")
    assert (
        tuple(response.json()["rows"][0][key] for key in ("current_rating", "total", "final_mark"))
        == expected
    )


@pytest.mark.parametrize("legacy_book", [False, True])
async def test_journal_populates_gradebook_via_cli_and_shared_rating(rating_world, tmp_path, legacy_book):
    """Прочитать через HTTP записи штатной команды над обычными данными журнала."""
    ctx = rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    env = {
        **os.environ,
        "APP_ENV": "dev",
        "LKS_DB_DSN": os.environ["LKS_STATEMENTS_TEST_DSN"],
        "STATEMENT_RATING_BINDINGS_FILE": str(rating_world.file),
    }
    student_id = str(ctx.student_id)
    student = User(student_id, "student", ("student",))
    office = User(str(ctx.outsider), "office", ("admin",))
    newcomer = uuid4()
    base = f"/api/v1/gradebook/{student_id}"
    mapping = tmp_path / "gradebook.json"
    academic = {
        "offering_id": str(ctx.offering_id),
        "period_id": str(ctx.period),
        "attestation_id": "exam",
        "semester": 1,
        "discipline_name": "Алгебра",
    }

    async def sync(data, *, error=None):
        await sync_gradebook(mapping, env, data, error=error)

    async def import_legacy(book_number, *, plan_id=None, disciplines=None):
        async with ctx.sessions.begin() as session:
            return await GradebookRepository(session).import_projection(
                TranscriptSnapshot(
                    source="tandem",
                    external_id="legacy-" + student_id,
                    student_id=ctx.student_id,
                    observed_at=datetime.now(UTC),
                    book_number=book_number,
                    source_plan_id=plan_id,
                    plan_disciplines=disciplines,
                )
            )

    async def close_statement(workflow):
        ctx.user["current"] = ctx.teacher
        for action in ("submit", "sign"):
            response = await ctx.client.post(workflow + "/" + action, json={"revision": 1})
            assert response.status_code == 200, response.text
        ctx.user["current"] = office
        closed = await ctx.client.post(workflow + "/close", json={"revision": 1})
        assert closed.status_code == 200, closed.text
        return closed.json()

    async def reopen_statement(workflow, closed):
        ctx.user["current"] = office
        response = await ctx.client.post(
            workflow + "/reopen",
            json={
                "revision": closed["version"],
                "workflow_revision": closed["workflow_revision"],
                "reason": "Открытие периода для исправления результатов",
            },
        )
        assert response.status_code == 200, response.text

    try:
        ctx.user["current"] = student
        assert (await ctx.client.get(base + "/semesters")).status_code == 404
        legacy_id = await import_legacy("Старая книжка") if legacy_book else None
        await sync(academic)
        semester = await ctx.client.get(base + "/semesters/1")
        assert semester.status_code == 200
        assert semester.json()["book_number"] == ("Старая книжка" if legacy_book else None)
        assessment = semester.json()["assessments"][0]
        assert assessment["publication_state"] == "pending" and assessment["result"] is None
        assert (await ctx.client.get(base + "/progress")).json() == {
            "status": "plan_unavailable",
            "percent": None,
        }

        ctx.user["current"] = ctx.teacher
        first = await prepare(ctx)
        if not legacy_book:
            original = ctx.source.snapshot
            ctx.source.snapshot = original.model_copy(
                update={"source_guid": uuid4(), "source_identity_hash": None, "version": 2}
            )
            draft = await prepare(ctx)
            ctx.source.snapshot = original
        workflow = f"/api/v1/statements/{first['id']}"
        calculated = await ctx.client.post(workflow + "/refresh-rating", json={"revision": 1})
        assert calculated.status_code == 200, calculated.text
        final_mark = calculated.json()["rows"][0]["final_mark"]
        assert final_mark == "3"
        closed = await close_statement(workflow)

        selected = academic | {"statement_id": first["id"]}
        await sync(selected)
        ctx.user["current"] = student
        published = (await ctx.client.get(base + "/semesters/1")).json()["assessments"][0]
        assert published["id"] == assessment["id"] and published["publication_state"] == "published"
        assert published["result"]["value"] == final_mark and published["result"]["positive"] is True
        assert (await ctx.client.get(base + "/progress")).json()["status"] == "plan_unavailable"
        async with ctx.sessions() as session:
            entry = await session.get(GradebookEntry, UUID(assessment["id"]))
            assert entry.source == "journal" and entry.source_statement_id == first["id"]
            assert entry.source_result_id == "10"
            assert entry.source_statement_closed_at == datetime.fromisoformat(closed["closed_at"])
        study = selected | {
            "plans": {
                student_id: {
                    "plan_id": "verified-plan",
                    "observed_at": datetime.now(UTC).isoformat(),
                    "confirmed": True,
                    "disciplines": {published["discipline_id"]: ["exam"]},
                }
            }
        }
        await sync(study)
        assert (await ctx.client.get(base + "/progress")).json() == {"status": "available", "percent": 100.0}
        events = select(func.count()).select_from(OutboxEvent).where(OutboxEvent.subject == student_id)
        async with ctx.sessions() as session:
            before = await session.scalar(events)
        await sync(study)
        async with ctx.sessions() as session:
            assert await session.scalar(events) == before

        if legacy_book:
            exact_pair = {published["discipline_id"]: ["exam"]}
            assert (await ctx.client.get(base + "/semesters")).json()["book_number"] == "Старая книжка"
            assert await import_legacy("Уточнённая книжка") == legacy_id
            assert (await ctx.client.get(base + "/semesters")).json()["book_number"] == "Уточнённая книжка"
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "available",
                "percent": 100.0,
            }
            assert (
                await import_legacy(
                    "Уточнённая книжка",
                    plan_id="verified-plan",
                    disciplines=exact_pair,
                )
                == legacy_id
            )
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "available",
                "percent": 100.0,
            }
            for plan_id, disciplines in (
                ("other-plan", exact_pair),
                ("verified-plan", {published["discipline_id"]: ["other-exam"]}),
                ("verified-plan", {"other-discipline": ["exam"]}),
            ):
                assert (
                    await import_legacy("Уточнённая книжка", plan_id=plan_id, disciplines=disciplines)
                    == legacy_id
                )
                assert (await ctx.client.get(base + "/progress")).json() == {
                    "status": "available",
                    "percent": 0.0,
                }
            assert (
                await import_legacy("Уточнённая книжка", plan_id="verified-plan", disciplines={}) == legacy_id
            )
            await sync(study, error="gradebook_plan_source_conflict")
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "empty_plan",
                "percent": None,
            }
            await import_legacy("Уточнённая книжка")
            study["plans"][student_id].update(
                observed_at=datetime.now(UTC).isoformat(),
                disciplines={published["discipline_id"]: ["other-exam"]},
            )
            await sync(study)
            await import_legacy("Уточнённая книжка", plan_id="verified-plan", disciplines=exact_pair)
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "available",
                "percent": 0.0,
            }
            await import_legacy("Уточнённая книжка")
            study["plans"][student_id].update(
                observed_at=datetime.now(UTC).isoformat(), disciplines=exact_pair
            )
            await sync(study)
            await import_legacy("Уточнённая книжка", plan_id="verified-plan", disciplines=exact_pair)
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "available",
                "percent": 100.0,
            }
            external = GradebookEntry(
                source="tandem",
                external_id="source-exam-" + student_id,
                observed_at=datetime.now(UTC),
                student_id=ctx.student_id,
                offering_id=ctx.offering_id,
                discipline_id=published["discipline_id"],
                discipline_name=academic["discipline_name"],
                plan_attestation_id="exam",
                semester=1,
                teachers=[],
                publication_state="pending",
            )
            async with ctx.sessions.begin() as session:
                await GradebookRepository(session).import_projection(external)
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "available",
                "percent": 100.0,
            }
            external.observed_at = datetime.now(UTC)
            external.publication_state = "published"
            external.result_value = "Закрыто"
            external.result_date = date.today()
            external.source_result_id = str(uuid4())
            external.source_statement_id = str(uuid4())
            external.source_statement_closed_at = datetime.now(UTC)
            async with ctx.sessions.begin() as session:
                external_id = await GradebookRepository(session).import_projection(external)
            current = (await ctx.client.get(base + "/semesters/1")).json()["assessments"]
            external_result = next(row["result"] for row in current if row["id"] == str(external_id))
            assert external_result["value"] == "Закрыто" and external_result["positive"] is None
            assert (await ctx.client.get(base + "/progress")).json() == {
                "status": "available",
                "percent": 0.0,
            }
            for value, positive, percent in (("2", False, 0.0), ("4", True, 100.0)):
                external.observed_at = datetime.now(UTC)
                external.result_value = value
                external.result_positive = positive
                async with ctx.sessions.begin() as session:
                    assert await GradebookRepository(session).import_projection(external) == external_id
                assert (await ctx.client.get(base + "/progress")).json() == {
                    "status": "available",
                    "percent": percent,
                }
            return

        closed_http = (await ctx.client.get(base + "/semesters/1")).json()
        await sync(academic | {"statement_id": draft["id"]}, error="gradebook_statement_source_conflict")
        assert (await ctx.client.get(base + "/semesters/1")).json() == closed_http
        async with ctx.sessions() as session:
            assert await session.scalar(events) == before
            original_entry = await session.get(GradebookEntry, UUID(assessment["id"]))
            original_confirmation = (
                original_entry.source,
                original_entry.source_statement_id,
                original_entry.source_result_id,
                original_entry.source_statement_closed_at,
            )
        async with ctx.sessions.begin() as session:
            former_member = await session.get(JournalStudent, ctx.student_id)
            former_member.group_id = None
            session.add(JournalStudent(id=newcomer, name="Новый студент", group_id=ctx.group))
        await sync(study)
        assert (await ctx.client.get(base + "/semesters/1")).json() == closed_http
        assert (await ctx.client.get(base + "/progress")).json() == {"status": "available", "percent": 100.0}
        ctx.user["current"] = User(str(newcomer), "new_student", ("student",))
        assert (await ctx.client.get(f"/api/v1/gradebook/{newcomer}/semesters")).status_code == 404
        async with ctx.sessions.begin() as session:
            entry = await session.get(GradebookEntry, UUID(assessment["id"]))
            assert (
                entry.source,
                entry.source_statement_id,
                entry.source_result_id,
                entry.source_statement_closed_at,
            ) == original_confirmation
            assert await session.scalar(events) == before
            former_member = await session.get(JournalStudent, ctx.student_id)
            former_member.group_id = ctx.group
            await session.execute(delete(JournalStudent).where(JournalStudent.id == newcomer))

        await reopen_statement(workflow, closed)
        ctx.user["current"] = student
        reopened_entry = (await ctx.client.get(base + "/semesters/1")).json()["assessments"][0]
        assert reopened_entry["publication_state"] == "correcting" and reopened_entry["result"] is None
        assert (await ctx.client.get(base + "/progress")).json() == {"status": "available", "percent": 0.0}
        await sync(selected)
        assert (await ctx.client.get(base + "/semesters/1")).json()["assessments"] == [reopened_entry]
        study["plans"][student_id].update(
            observed_at=datetime.now(UTC).isoformat(), confirmed=False, disciplines=None
        )
        await sync(academic | {"plans": study["plans"]})
        assert (await ctx.client.get(base + "/progress")).json() == {
            "status": "plan_unavailable",
            "percent": None,
        }
        ctx.user["current"] = ctx.teacher
        journal = f"/api/v1/journal/offerings/{ctx.offering_id}"
        grades = await ctx.client.get(journal + "/grades")
        assert grades.status_code == 200, grades.text
        assert len(grades.json()) == 2
        for grade in grades.json():
            response = await ctx.client.patch(
                f"/api/v1/journal/grades/{grade['id']}",
                headers={"If-Match": grade["etag"]},
                json={"value": "5"},
            )
            assert response.status_code == 200, response.text
        attendance = await ctx.client.post(
            journal + "/attendance:bulk",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "lesson_id": str(rating_world.lessons[1]),
                "items": [{"student_id": student_id, "status": "present"}],
            },
        )
        assert attendance.status_code == 200 and attendance.json()["updated"] == 1, attendance.text
        stale_closure = await close_statement(workflow)
        assert stale_closure["rows"][0]["final_mark"] == final_mark
        await sync(selected, error="gradebook_statement_total_unconfirmed")
        ctx.user["current"] = student
        assert (await ctx.client.get(base + "/semesters/1")).json()["assessments"] == [reopened_entry]

        await reopen_statement(workflow, stale_closure)
        ctx.user["current"] = ctx.teacher
        response = await ctx.client.post(workflow + "/refresh-rating", json={"revision": 1})
        assert response.status_code == 200, response.text
        closed = await close_statement(workflow)
        env["STATEMENT_RATING_BINDINGS_FILE"] = str(tmp_path / "missing-rating-map.json")
        await sync(selected)
        ctx.user["current"] = student
        reissued = (await ctx.client.get(base + "/semesters/1")).json()["assessments"][0]
        assert reissued["id"] == assessment["id"] and reissued["publication_state"] == "published"
        assert reissued["result"]["value"] == closed["rows"][0]["final_mark"] != final_mark
        async with ctx.sessions() as session:
            entry = await session.get(GradebookEntry, UUID(assessment["id"]))
            assert entry.source_statement_id == original_confirmation[1]
            assert entry.source_result_id == original_confirmation[2]
            assert entry.source_statement_closed_at == datetime.fromisoformat(closed["closed_at"])
    finally:
        async with ctx.sessions.begin() as session:
            await session.execute(
                delete(GradebookEntry).where(GradebookEntry.student_id.in_((ctx.student_id, newcomer)))
            )
            await session.execute(
                delete(GradebookJournalPlan).where(GradebookJournalPlan.student_id == ctx.student_id)
            )
            await session.execute(
                delete(TranscriptSnapshot).where(TranscriptSnapshot.student_id == ctx.student_id)
            )
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == str(newcomer)))
            await session.execute(delete(JournalStudent).where(JournalStudent.id == newcomer))


@pytest.mark.parametrize(
    "reopen_path", ["predecessor", "neighbor", "reclosed_predecessor", "legacy", "legacy_ambiguous"]
)
async def test_journal_gradebook_replaces_only_invalidated_statement(rating_world, tmp_path, reopen_path):
    """Заменить результат по явной связи после открытия периода и сохранить историческое закрытие."""
    ctx = rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    student = User(str(ctx.student_id), "student", ("student",))
    office = User(str(ctx.outsider), "office", ("admin",))
    student_path = f"/api/v1/gradebook/{ctx.student_id}/semesters/1"
    mapping = tmp_path / "gradebook-successor.json"
    env = {**os.environ, "APP_ENV": "dev", "LKS_DB_DSN": os.environ["LKS_STATEMENTS_TEST_DSN"]}
    academic = {
        "offering_id": str(ctx.offering_id),
        "period_id": str(ctx.period),
        "attestation_id": "exam",
        "semester": 1,
        "discipline_name": "Алгебра",
    }
    original = ctx.source.snapshot.model_copy(deep=True)
    bindings = json.loads(rating_world.file.read_text(encoding="utf-8"))
    events = select(func.count()).select_from(OutboxEvent).where(OutboxEvent.subject == str(ctx.student_id))

    async def sync(data, *, error=None):
        await sync_gradebook(mapping, env, data, error=error)

    async def assessment():
        ctx.user["current"] = student
        response = await ctx.client.get(student_path)
        assert response.status_code == 200, response.text
        (assessment,) = response.json()["assessments"]
        return assessment

    async def event_count():
        async with ctx.sessions() as session:
            return await session.scalar(events)

    async def prepare_bound_statement(slot_id, final_points):
        guid = uuid4()
        source = rating_world.manifest
        slot = source["slots"]["10"] | {"final_points": final_points}
        binding = source | {"source_statement_guid": str(guid), "slots": {slot_id: slot}}
        bindings[str(guid)] = binding
        rating_world.file.write_text(json.dumps(bindings), encoding="utf-8")
        identity = statement_identity_digest(
            guid,
            original.version,
            UUID(binding["source_journal_guid"]),
            UUID(binding["source_period_guid"]),
            {
                slot_id: (
                    ctx.student_id,
                    ctx.group,
                    slot["source_wpe_id"],
                    UUID(slot["source_wpe_guid"]),
                )
            },
        )
        ctx.source.snapshot = original.model_copy(
            update={
                "source_guid": guid,
                "source_identity_hash": identity,
                "rows": [original.rows[0].model_copy(update={"source_slot_id": slot_id})],
            },
            deep=True,
        )
        ctx.user["current"] = ctx.teacher
        return await prepare(ctx)

    async def refresh(document):
        ctx.user["current"] = ctx.teacher
        response = await ctx.client.post(
            f"/api/v1/statements/{document['id']}/refresh-rating", json={"revision": document["version"]}
        )
        assert response.status_code == 200, response.text

    async def close(document):
        path = f"/api/v1/statements/{document['id']}"
        ctx.user["current"] = ctx.teacher
        for action in ("submit", "sign"):
            response = await ctx.client.post(path + "/" + action, json={"revision": document["version"]})
            assert response.status_code == 200, response.text
        ctx.user["current"] = office
        response = await ctx.client.post(path + "/close", json={"revision": document["version"]})
        assert response.status_code == 200, response.text
        return response.json()

    async def reopen(document):
        ctx.user["current"] = office
        response = await ctx.client.post(
            f"/api/v1/statements/{document['id']}/reopen",
            json={
                "revision": document["version"],
                "workflow_revision": document["workflow_revision"],
                "reason": "Подтверждение исправления аттестации",
            },
        )
        assert response.status_code == 200, response.text

    try:
        old = await prepare(ctx)
        neighbor = await prepare_bound_statement("20", 6.0)
        await refresh(old)
        await refresh(neighbor)
        old = await close(old)
        old_mapping = academic | {"statement_id": old["id"]}
        await sync(old_mapping)
        published = await assessment()
        assert published["result"]["value"] == "3"
        before = await event_count()
        neighbor_mapping = academic | {
            "statement_id": neighbor["id"],
            "replaces_statement_id": old["id"],
        }
        await sync(neighbor_mapping, error="gradebook_statement_source_conflict")
        assert await assessment() == published and await event_count() == before
        neighbor = await close(neighbor)
        before = await event_count()
        await sync(neighbor_mapping, error="gradebook_statement_source_conflict")
        assert await assessment() == published and await event_count() == before

        legacy = reopen_path in {"legacy", "legacy_ambiguous"}
        if legacy:
            first_closure = datetime.fromisoformat(old["closed_at"])
            imported_closure = (
                first_closure + timedelta(microseconds=1)
                if reopen_path == "legacy_ambiguous"
                else first_closure
            )
            ctx.user["current"] = ctx.teacher
            ctx.source.snapshot = SourceStatement.model_validate(
                {key: value for key, value in old.items() if key not in {"id", "imported_at"}}
                | {
                    "source_status": "closed",
                    "closed_at": imported_closure,
                    "source_identity_hash": original.source_identity_hash,
                }
            )
            old = await prepare(ctx)
            assert datetime.fromisoformat(old["closed_at"]) == imported_closure
            await sync(old_mapping)

        await reopen(neighbor if reopen_path == "neighbor" else old)
        correcting = await assessment()
        assert correcting["publication_state"] == "correcting" and correcting["result"] is None
        if reopen_path != "neighbor":
            await sync(old_mapping)
            async with ctx.sessions.begin() as session:
                entry = await session.get(GradebookEntry, UUID(published["id"]))
                assert entry.source_result_id == "10"
                assert entry.source_statement_closed_at == datetime.fromisoformat(old["closed_at"])
                if legacy:
                    archived = await session.execute(
                        select(StatementRevision.action, StatementRevision.snapshot).where(
                            StatementRevision.statement_id == UUID(old["id"]),
                            StatementRevision.action.in_(("imported", "reopen")),
                        )
                    )
                    assert {
                        action: datetime.fromisoformat(snapshot["closed_at"]) for action, snapshot in archived
                    } == {"imported": first_closure, "reopen": imported_closure}
                    # Ранее синхронизация снимала реквизиты закрытия со строки на исправлении.
                    entry.source_result_id = None
                    entry.source_statement_closed_at = None
                    legacy_observed_at = entry.observed_at

        successor = await prepare_bound_statement("30", 10.0)
        await refresh(successor)
        if reopen_path == "reclosed_predecessor":
            await refresh(old)
            reclosed = await close(old)
            await sync(old_mapping)
        successor = await close(successor)
        successor_mapping = academic | {"statement_id": successor["id"]}
        before = await event_count()
        await sync(successor_mapping, error="gradebook_statement_source_conflict")
        assert await event_count() == before

        successor_mapping["replaces_statement_id"] = old["id"]
        if reopen_path == "reclosed_predecessor":
            await sync(successor_mapping, error="gradebook_statement_source_conflict")
            retained = await assessment()
            assert retained["id"] == published["id"] and retained["publication_state"] == "published"
            assert retained["result"]["value"] == reclosed["rows"][0]["final_mark"]
            assert await event_count() == before
            async with ctx.sessions() as session:
                entry = await session.get(GradebookEntry, UUID(published["id"]))
                assert entry.source_statement_id == old["id"]
                assert entry.source_statement_closed_at == datetime.fromisoformat(reclosed["closed_at"])
            return

        if reopen_path == "legacy_ambiguous":
            await sync(successor_mapping, error="gradebook_statement_source_conflict")
            assert await assessment() == correcting and await event_count() == before
            async with ctx.sessions.begin() as session:
                entry = await session.get(GradebookEntry, UUID(published["id"]))
                assert entry.source_statement_id == old["id"] and entry.observed_at == legacy_observed_at
                assert entry.source_result_id is None and entry.source_statement_closed_at is None
                entry.source_result_id = "10"
                entry.source_statement_closed_at = imported_closure

        assert await assessment() == correcting
        await sync(successor_mapping)
        updated = await assessment()
        assert updated["id"] == published["id"]
        assert updated["publication_state"] == "published"
        assert updated["result"]["value"] == successor["rows"][0]["final_mark"] != "3"
        assert await event_count() == before + 1
        async with ctx.sessions() as session:
            entry = await session.get(GradebookEntry, UUID(published["id"]))
            assert entry.source == "journal" and entry.source_statement_id == successor["id"]
            assert entry.source_result_id == "30"
            assert entry.source_statement_closed_at == datetime.fromisoformat(successor["closed_at"])

        ctx.user["current"] = office
        history = await ctx.client.get(f"/api/v1/statements/{old['id']}/versions/{old['workflow_revision']}")
        assert history.status_code == 200, history.text
        for key in ("id", "source_guid", "version", "closed_at", "rows"):
            assert history.json()[key] == old[key]

        await sync(
            old_mapping | {"replaces_statement_id": successor["id"]},
            error=(
                "gradebook_statement_obsolete"
                if reopen_path == "neighbor"
                else "gradebook_statement_source_conflict"
            ),
        )
        await sync(successor_mapping)
        assert await assessment() == updated and await event_count() == before + 1
    finally:
        async with ctx.sessions.begin() as session:
            await session.execute(delete(GradebookEntry).where(GradebookEntry.student_id == ctx.student_id))


async def test_reopening_period_invalidates_cached_progress_of_another_statement(statements_api, redis_cache):
    """Сменить поколение двух закрытых ведомостей с разным составом студентов."""
    ctx = statements_api
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    second = uuid4()
    async with ctx.sessions.begin() as session:
        session.add(JournalStudent(id=second, name="Студент второй ведомости", group_id=ctx.group))
    path = f"/api/v1/gradebook/{second}/progress"
    try:
        first = await prepare(ctx)
        original = ctx.source.snapshot
        ctx.source.snapshot = original.model_copy(
            update={
                "source_guid": uuid4(),
                "version": 2,
                "rows": [original.rows[0].model_copy(update={"student_id": second})],
            }
        )
        other = await prepare(ctx)
        workflows = [f"/api/v1/statements/{sheet['id']}" for sheet in (first, other)]
        for version, workflow in enumerate(workflows, start=1):
            for action in ("submit", "sign"):
                result = await ctx.client.post(f"{workflow}/{action}", json={"revision": version})
                assert result.status_code == 200, result.text
        office = User(str(ctx.outsider), "office", ("admin",))
        ctx.user["current"] = office
        closed = []
        for version, workflow in enumerate(workflows, start=1):
            result = await ctx.client.post(f"{workflow}/close", json={"revision": version})
            assert result.status_code == 200, result.text
            closed.append(result.json())

        async with ctx.sessions.begin() as session:
            offering = await session.get(Offering, ctx.offering_id)
            discipline = str(offering.curriculum_unit_id)
            repository = GradebookRepository(session)
            await repository.import_journal_plan(
                GradebookJournalPlan(
                    student_id=second,
                    source_plan_id="confirmed-plan",
                    observed_at=datetime.now(UTC),
                    plan_disciplines={discipline: ["exam"]},
                )
            )
            await repository.import_projection(
                GradebookEntry(
                    source="journal",
                    external_id=str(uuid4()),
                    observed_at=datetime.now(UTC),
                    student_id=second,
                    offering_id=ctx.offering_id,
                    semester=1,
                    discipline_id=discipline,
                    discipline_name="Алгебра",
                    plan_attestation_id="exam",
                    teachers=[],
                    publication_state="published",
                    result_value="5",
                    result_positive=True,
                    source_result_id="10",
                    source_statement_id=other["id"],
                    source_statement_closed_at=datetime.fromisoformat(closed[1]["closed_at"]),
                )
            )

        events = select(OutboxEvent).where(
            OutboxEvent.event_type == GRADEBOOK_UPDATED, OutboxEvent.subject == str(second)
        )
        async with ctx.sessions() as session:
            before_revision = (await session.get(GradebookJournalPlan, second)).progress_revision
            before_events = {event.id for event in await session.scalars(events)}
        assert before_revision is not None
        ctx.user["current"] = User(str(second), "student", ("student",))
        assert (await ctx.client.get(path)).json() == {"status": "available", "percent": 100.0}
        assert (await ctx.client.get(path)).json() == {"status": "available", "percent": 100.0}
        assert redis_cache.set.await_count == 1

        ctx.user["current"] = office
        reopened = await ctx.client.post(
            workflows[0] + "/reopen",
            json={
                "revision": 1,
                "workflow_revision": closed[0]["workflow_revision"],
                "reason": "Открытие периода для исправления результатов",
            },
        )
        assert reopened.status_code == 200, reopened.text
        async with ctx.sessions() as session:
            new_revision = (await session.get(GradebookJournalPlan, second)).progress_revision
            new_events = [event for event in await session.scalars(events) if event.id not in before_events]
        assert new_revision is not None and new_revision != before_revision
        assert [event.data for event in new_events] == [
            {"student_id": str(second), "revision": str(new_revision), "reason": "statement"}
        ]
        ctx.user["current"] = User(str(second), "student", ("student",))
        assert (await ctx.client.get(path)).json() == {"status": "available", "percent": 0.0}
        assert redis_cache.set.await_count == 2
    finally:
        async with ctx.sessions.begin() as session:
            await session.execute(delete(GradebookEntry).where(GradebookEntry.student_id == second))
            await session.execute(
                delete(GradebookJournalPlan).where(GradebookJournalPlan.student_id == second)
            )
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == str(second)))
            await session.execute(delete(JournalStudent).where(JournalStudent.id == second))


@pytest.mark.parametrize(
    "corruption",
    [
        "journal",
        "period",
        "fingerprint",
        "version",
        "slot",
        "wpe",
        "student",
        "group",
        "rules",
        "lesson",
        "grade",
        "final_points",
    ],
)
async def test_refresh_rejects_stale_or_substituted_bindings_atomically(rating_world, corruption):
    w, ctx = rating_world, rating_world.ctx
    first = await prepare(ctx)
    if corruption in {"rules", "lesson", "grade"}:
        async with ctx.sessions.begin() as session:
            if corruption == "rules":
                await session.execute(
                    update(GradingRuleSnapshot)
                    .where(GradingRuleSnapshot.offering_id == ctx.offering_id)
                    .values(revision="a" * 64)
                )
            elif corruption == "lesson":
                record = await session.get(GradingRuleSnapshot, ctx.offering_id)
                payload = dict(record.payload)
                payload["events"][0]["lesson_id"] = str(uuid4())
                from app.domain.brs import GradingRules
                from app.repositories.grading_rules import rule_revision

                rules = GradingRules.model_validate(payload)
                record.payload, record.revision = payload, rule_revision(rules)
                w.manifest["rule_revision"] = record.revision
            else:
                await session.execute(
                    update(Grade).where(Grade.offering_id == ctx.offering_id).values(value="н/а")
                )
    else:
        keys = {
            "journal": "source_journal_guid",
            "period": "source_period_guid",
            "fingerprint": "rule_revision",
            "version": "statement_version",
        }
        if corruption in keys:
            w.manifest[keys[corruption]] = (
                "a" * 64 if corruption == "fingerprint" else 2 if corruption == "version" else str(uuid4())
            )
        elif corruption == "slot":
            w.manifest["slots"]["11"] = w.manifest["slots"].pop("10")
        else:
            key = {
                "wpe": "source_wpe_guid",
                "student": "student_id",
                "group": "group_id",
                "final_points": "final_points",
            }[corruption]
            w.manifest["slots"]["10"][key] = None if corruption == "final_points" else str(uuid4())
    w.file.write_text(json.dumps({str(ctx.source.snapshot.source_guid): w.manifest}), encoding="utf-8")
    before = await state(ctx, first["id"])
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1})
    assert response.status_code == 503, response.text
    assert await state(ctx, first["id"]) == before


@pytest.mark.parametrize("rating_world", [WEIGHTED_SCRIPT, AVERAGE_SCRIPT], indirect=True)
@pytest.mark.parametrize("kind", ["retake_2", "academic_difference"])
async def test_refresh_excludes_current_rating_but_calculates_final_control(rating_world, kind, monkeypatch):
    monkeypatch.setattr(
        "app.services.statement_rating.TandemSummaryCalculation.calculate",
        AsyncMock(side_effect=AssertionError("Текущий рейтинг не применяется")),
    )
    ctx = rating_world.ctx
    ctx.source.snapshot.kind = kind
    ctx.source.snapshot.rows[0].current_rating = None
    first = await prepare(ctx)
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1})
    assert response.status_code == 200, response.text
    assert response.json()["rows"][0]["total"] == (
        "3.0" if rating_world.checked.rules.script_hash == WEIGHTED_SCRIPT else "6.0"
    )
    assert (await ctx.client.get(f"/api/v1/statements/{first['id']}")).json()["rows"][0][
        "current_rating"
    ] is None


@pytest.mark.parametrize("pool_size", [1, 2])
async def test_real_reader_uses_request_connection_under_parallel_pool_limit(
    statements_api, tmp_path, monkeypatch, pool_size
):
    ctx = statements_api
    engine = create_async_engine(ctx.engine.url, pool_size=pool_size, max_overflow=0, pool_timeout=0.5)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    guid = ctx.source.snapshot.source_guid
    source_journal, source_wpe, source_group = uuid4(), uuid4(), uuid4()
    binding = {
        "source_journal_guid": str(source_journal),
        "source_period_guid": str(ctx.period),
        "source_slots": {
            "10": {"wpe_id": "40", "wpe_guid": str(source_wpe), "academic_group_guid": str(source_group)}
        },
        "offering_id": str(ctx.offering_id),
        "period_id": str(ctx.period),
        "version": 1,
        "kind": "regular",
        "discriminator": 664,
        "discipline": "Алгебра",
        "period": "Осень",
        "student_ids": {"20": str(ctx.student_id)},
        "student_groups": {"20": ctx.group},
        "source_utc_offset_minutes": 180,
        "mark_values": {},
        "rating_part_number": 1,
        "rating_divisor": "1000",
        "total_divisor": "1000",
    }
    file = tmp_path / "source.json"
    file.write_text(json.dumps({str(guid): binding}), encoding="utf-8")
    record = {
        "discriminator": 664,
        "source_status": "noMark",
        "number_p": "42",
        "formingdate_p": None,
        "fixationdate_p": None,
        "closedate_p": None,
        "slots": [
            {
                "slot_id": "10",
                "student_id": "20",
                "ratings": [],
                "marks": [],
                "identity_paths": [
                    {
                        "student_id": "20",
                        "student_guid": str(ctx.student_id),
                        "wpe_id": "40",
                        "wpe_guid": str(source_wpe),
                        "journal_guid": str(source_journal),
                        "period_guid": str(ctx.period),
                        "academic_group_id": ctx.group,
                        "academic_group_guid": str(source_group),
                    }
                ],
            }
        ],
    }

    async def fetch(*args):
        await asyncio.sleep(0.05)
        return [record]

    transport = SimpleNamespace(connect=AsyncMock(), fetch=AsyncMock(side_effect=fetch))
    app.state.db_sessions = sessions
    app.state.statement_source = TandemStatementSource(transport, str(file))
    keys = [uuid4() for _ in range(pool_size + 1)]

    async def post(key):
        return await ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(key)},
            json={"source_guid": str(guid), "revision": 1},
        )

    try:
        responses = await asyncio.wait_for(asyncio.gather(*[post(key) for key in keys]), 5)
        assert all(r.status_code == 201 for r in responses), [r.text for r in responses]
        assert len({r.json()["id"] for r in responses}) == 1
        assert transport.fetch.await_count == len(keys)
        assert (await post(keys[0])).json() == responses[0].json()
        assert transport.fetch.await_count == len(keys)
        # Ошибка разрешения студента откатывает резервирование ключа и данные.
        binding["student_ids"]["20"] = str(uuid4())
        file.write_text(json.dumps({str(guid): binding}), encoding="utf-8")
        failed_key = uuid4()
        before = await state(ctx, responses[0].json()["id"])
        failed = await post(failed_key)
        assert failed.status_code == 503 and failed.json()["code"] == "statement_mapping_unavailable"
        async with sessions() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(StatementImportRequest)
                    .where(StatementImportRequest.key == failed_key)
                )
                == 0
            )
        assert await state(ctx, responses[0].json()["id"]) == before
    finally:
        await engine.dispose()


async def test_rating_cannot_mutate_its_argument_to_replace_row_identity(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    app.state.statement_policy = ExplicitTestPolicy()

    async def refresh(current, **kwargs):
        current.rows[0].source_slot_id = "подмена"
        current.version += 1
        return current

    app.state.statement_rating = SimpleNamespace(refresh=refresh)
    before = await state(ctx, first["id"])
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1})
    assert response.status_code == 503 and response.json()["code"] == "statement_policy_invalid"
    assert await state(ctx, first["id"]) == before


@pytest.mark.parametrize("existing", [False, True])
async def test_guid_import_lock_precedes_source_read_and_preserves_latest_snapshot(statements_api, existing):
    from io import BytesIO

    from openpyxl import load_workbook
    from pypdf import PdfReader

    ctx = statements_api
    if existing:
        await prepare(ctx)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def source_get(guid, **kwargs):
        nonlocal calls
        calls += 1
        captured = ctx.source.snapshot.model_copy(deep=True)
        if calls == 1:
            entered.set()
            await release.wait()
        return captured

    ctx.source.get = source_get
    first = asyncio.create_task(prepare(ctx))
    await asyncio.wait_for(entered.wait(), 3)
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={"source_status": "fixDocument", "fixed_at": datetime.now(UTC)}, deep=True
    )
    ctx.source.snapshot.rows[0].final_mark = "5"
    second = asyncio.create_task(prepare(ctx))
    try:
        await asyncio.sleep(0.1)
        assert calls == 1 and not second.done()
    finally:
        release.set()
    one, two = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert calls == 2 and one["id"] == two["id"]
    path = f"/api/v1/statements/{two['id']}"
    saved = (await ctx.client.get(path)).json()
    assert saved["fixed_at"] is not None and saved["rows"][0]["final_mark"] == "5"
    assert saved["source_status"] == "fixDocument" and saved["version"] == 1
    excel = await ctx.client.get(path + "/excel")
    pdf = await ctx.client.get(path + "/pdf")
    sheet = load_workbook(BytesIO(excel.content)).active
    final_column = next(cell.column for cell in sheet[10] if cell.value == "Итоговый ЭК")
    assert sheet.cell(11, final_column).value == "5"
    assert "fixDocument" in "".join(page.extract_text() for page in PdfReader(BytesIO(pdf.content)).pages)
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TandemOutbox)
                .where(TandemOutbox.source_table == "statement", TandemOutbox.record_id == saved["id"])
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementEvent)
                .where(StatementEvent.statement_id == UUID(saved["id"]))
            )
            == 0
        )
    ctx.source.snapshot.rows[0].final_mark = "4"
    conflicting = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={"source_guid": str(ctx.source.snapshot.source_guid), "revision": 1},
    )
    assert conflicting.status_code == 409 and conflicting.json()["code"] == "statement_fixed_conflict"


@pytest.mark.parametrize("corruption", ["top", "slots", "points", "bool", "string", "version"])
async def test_bad_raw_rating_map_rolls_back_all_local_writes(rating_world, corruption):
    ctx, w = rating_world.ctx, rating_world
    first = await prepare(ctx)
    raw = json.dumps({str(ctx.source.snapshot.source_guid): w.manifest})
    if corruption == "top":
        raw = raw[:-1] + "," + raw[1:]
    elif corruption == "slots":
        value = json.dumps(w.manifest["slots"]["10"])
        raw = raw.replace('"slots": {"10": ' + value, '"slots": {"10": ' + value + ', "10": ' + value)
    elif corruption == "points":
        raw = raw.replace('"final_points": 6.0', '"final_points": 6.0, "final_points": 1')
    elif corruption == "version":
        raw = raw.replace('"statement_version": 1', '"statement_version": true')
    else:
        raw = raw.replace(
            '"final_points": 6.0', '"final_points": ' + ("true" if corruption == "bool" else '"1"')
        )
    w.file.write_text(raw, encoding="utf-8")
    before = await state(ctx, first["id"])
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1})
    assert response.status_code == 503 and response.json()["code"] == "statement_rating_mapping_unavailable"
    assert await state(ctx, first["id"]) == before


@pytest.mark.parametrize("corruption", ["top", "groups", "students", "version", "part", "offset", "divisor"])
async def test_bad_raw_source_map_rolls_back_reservation(statements_api, tmp_path, corruption):
    ctx = statements_api
    guid = str(ctx.source.snapshot.source_guid)
    source_journal, source_wpe, source_group = uuid4(), uuid4(), uuid4()
    binding = {
        "source_journal_guid": str(source_journal),
        "source_period_guid": str(ctx.period),
        "source_slots": {
            "10": {"wpe_id": "40", "wpe_guid": str(source_wpe), "academic_group_guid": str(source_group)}
        },
        "offering_id": str(ctx.offering_id),
        "period_id": str(ctx.period),
        "version": 1,
        "kind": "regular",
        "discriminator": 664,
        "discipline": "Алгебра",
        "period": "Осень",
        "student_ids": {"20": str(ctx.student_id)},
        "student_groups": {"20": ctx.group},
        "source_utc_offset_minutes": 180,
        "mark_values": {},
        "rating_part_number": 1,
        "rating_divisor": "1000",
        "total_divisor": "1000",
    }
    raw = json.dumps({guid: binding})
    if corruption == "top":
        raw = raw[:-1] + "," + raw[1:]
    elif corruption == "groups":
        raw = raw.replace('"student_groups": {"20": ', '"student_groups": {"20": "подмена", "20": ')
    elif corruption == "students":
        raw = raw.replace('"student_ids": {"20": ', '"student_ids": {"20": "' + str(uuid4()) + '", "20": ')
    else:
        field, old, new = {
            "version": ("version", "1", "true"),
            "part": ("rating_part_number", "1", '"1"'),
            "offset": ("source_utc_offset_minutes", "180", "false"),
            "divisor": ("rating_divisor", '"1000"', "true"),
        }[corruption]
        raw = raw.replace(f'"{field}": {old}', f'"{field}": {new}')
    file = tmp_path / "source.json"
    file.write_text(raw, encoding="utf-8")
    transport = SimpleNamespace(
        connect=AsyncMock(),
        fetch=AsyncMock(side_effect=AssertionError("Не читать источник для некорректной карты")),
    )
    app.state.statement_source = TandemStatementSource(transport, str(file))
    key = uuid4()
    response = await ctx.client.post(
        "/api/v1/statements", headers={"Idempotency-Key": str(key)}, json={"source_guid": guid, "revision": 1}
    )
    assert response.status_code == 503 and response.json()["code"] == "statement_mapping_unavailable"
    transport.fetch.assert_not_awaited()
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementImportRequest)
                .where(StatementImportRequest.key == key)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(Statement).where(Statement.offering_id == ctx.offering_id)
            )
            == 0
        )


@pytest.mark.parametrize("rating_world", [WEIGHTED_SCRIPT, AVERAGE_SCRIPT], indirect=True)
@pytest.mark.parametrize("points", [0, 0.125, None])
async def test_rating_raw_points_preserve_zero_fraction_and_null(rating_world, points):
    w, ctx = rating_world, rating_world.ctx
    first = await prepare(ctx)
    w.manifest["slots"]["10"]["final_points"] = points
    w.file.write_text(json.dumps({str(ctx.source.snapshot.source_guid): w.manifest}), encoding="utf-8")
    before = await state(ctx, first["id"])
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1})
    if points is None and w.checked.rules.script_hash == WEIGHTED_SCRIPT:
        assert response.status_code == 503
        assert await state(ctx, first["id"]) == before
    else:
        assert response.status_code == 200, response.text
        expected = (
            ("4.0" if points is None else str(float(points)))
            if w.checked.rules.script_hash == AVERAGE_SCRIPT
            else "2.0"
        )
        assert response.json()["rows"][0]["total"] == expected


async def test_agreed_mutation_invariants_cannot_be_bypassed_by_test_policy(statements_api):
    ctx = statements_api
    app.state.statement_policy = ExplicitTestPolicy()
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    for action in ("sign", "close"):
        ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
        before = await state(ctx, first["id"])
        response = await ctx.client.post(path + "/" + action, json={"revision": 1})
        assert response.status_code == 503 and response.json()["code"] == "statement_policy_invalid"
        assert await state(ctx, first["id"]) == before
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200
    before = await state(ctx, first["id"])
    for action, method in [("", "patch"), ("/refresh-rating", "post"), ("/submit", "post")]:
        response = await getattr(ctx.client, method)(path + action, json={"revision": 1})
        assert response.status_code == 403 and response.json()["code"] == "statement_closed"
        assert await state(ctx, first["id"]) == before


@pytest.mark.parametrize("action", ["sign", "close"])
@pytest.mark.parametrize("field,value", [("current_rating", "1"), ("final_mark", "2"), ("total", "2")])
async def test_sign_and_close_cannot_change_frozen_results(statements_api, action, field, value):
    """Отклонить изменение зафиксированных результатов до записи и обеих очередей."""
    ctx = statements_api
    ctx.source.snapshot.source_status = "formed" if action == "sign" else "signed"
    ctx.source.snapshot.fixed_at = datetime.now(UTC)
    if action == "close":
        ctx.source.snapshot.signed_at = datetime.now(UTC)
        ctx.source.snapshot.signature_observed = True
        ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    row = ctx.source.snapshot.rows[0]
    row.current_rating, row.final_mark, row.total = "4", "5", "8"
    first = await prepare(ctx)
    before = await state(ctx, first["id"])

    async def apply(user, current, requested_action, data):
        decision = await ExplicitTestPolicy().apply(user, current, requested_action, data)
        setattr(decision.snapshot.rows[0], field, value)
        return decision

    app.state.statement_policy = SimpleNamespace(apply=apply)
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/{action}", json={"revision": 1})
    assert response.status_code == 503 and response.json()["code"] == "statement_policy_invalid"
    assert await state(ctx, first["id"]) == before
    # Тот же переход без побочной правки результатов остаётся доступен.
    app.state.statement_policy = ExplicitTestPolicy()
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/{action}", json={"revision": 1})
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == first["rows"]
    assert response.json()["signed_at" if action == "sign" else "closed_at"] is not None


async def confirm_local_exchange(ctx, statement_id):
    """Имитировать только локальное подтверждение обеих очередей без внешней доставки."""
    async with ctx.sessions.begin() as session:
        await session.execute(
            update(StatementEvent)
            .where(StatementEvent.statement_id == UUID(statement_id))
            .values(delivered_at=datetime.now(UTC))
        )
        await session.execute(
            update(TandemOutbox)
            .where(TandemOutbox.source_table == "statement", TandemOutbox.record_id == statement_id)
            .values(delivered_at=datetime.now(UTC))
        )


async def projection_and_files(ctx, statement_id):
    """Считать карточку и текст обоих готовых файлов для проверки атомарного отказа."""
    from io import BytesIO

    from openpyxl import load_workbook
    from pypdf import PdfReader

    path = f"/api/v1/statements/{statement_id}"
    card = (await ctx.client.get(path)).json()
    excel = await ctx.client.get(path + "/excel")
    pdf = await ctx.client.get(path + "/pdf")
    assert excel.status_code == pdf.status_code == 200
    cells = tuple(tuple(row) for row in load_workbook(BytesIO(excel.content)).active.values)
    text = "".join(page.extract_text() for page in PdfReader(BytesIO(pdf.content)).pages)
    return card, cells, text


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "version",
        "current_rating",
        "final_mark",
        "total",
        "student",
        "group",
        "admitted",
        "kind",
        "discipline",
        "template",
        "fixed_at",
    ],
)
async def test_signed_reimport_never_transfers_signature_to_changed_content(
    statements_api, confirmed, observed, change
):
    from app.schemas.statements import SourceStatement

    ctx = statements_api
    first = await prepare(ctx)
    app.state.statement_policy = ExplicitTestPolicy()
    path = f"/api/v1/statements/{first['id']}"
    assert (await ctx.client.post(path + "/submit", json={"revision": 1})).status_code == 200
    signed = await ctx.client.post(path + "/sign", json={"revision": 1})
    assert signed.status_code == 200
    incoming = SourceStatement.model_validate(
        {key: value for key, value in signed.json().items() if key not in {"id", "imported_at"}}
    )
    incoming.signature_observed = observed
    if not observed:
        incoming.signed_at, incoming.signed_by, incoming.signature_stub = None, None, False
    ctx.source.snapshot = incoming
    # Неизменное защищённое содержимое допускает неизвестную и совпадающую подпись.
    assert (await prepare(ctx))["signed_at"] == signed.json()["signed_at"]
    if confirmed:
        await confirm_local_exchange(ctx, first["id"])
    before = await state(ctx, first["id"])
    files_before = await projection_and_files(ctx, first["id"])
    if change == "version":
        incoming.version += 1
    elif change in {"current_rating", "final_mark", "total"}:
        setattr(incoming.rows[0], change, "2")
    elif change == "student":
        incoming.rows[0].student_id = uuid4()
    elif change == "group":
        incoming.rows[0].group_id = "подмена"
    elif change == "admitted":
        incoming.rows[0].admitted = True
    elif change == "kind":
        incoming.kind = "individual"
    elif change == "discipline":
        incoming.discipline = "Другая дисциплина"
    elif change == "template":
        incoming.template_id = "другой_шаблон"
    else:
        incoming.fixed_at = None
    key = uuid4()
    response = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(key)},
        json={"source_guid": str(incoming.source_guid), "revision": incoming.version},
    )
    assert response.status_code == 409 and response.json()["code"] == "statement_signature_conflict"
    assert await state(ctx, first["id"]) == before
    assert await projection_and_files(ctx, first["id"]) == files_before
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementImportRequest)
                .where(StatementImportRequest.key == key)
            )
            == 0
        )


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("change", ["stale_draft", "rating", "student", "version"])
async def test_fixed_reimport_cannot_return_to_draft_without_uo(statements_api, confirmed, change):
    from app.schemas.statements import SourceStatement

    ctx = statements_api
    original_key = uuid4()
    first = await prepare(ctx, original_key)
    draft = ctx.source.snapshot.model_copy(deep=True)
    app.state.statement_policy = ExplicitTestPolicy()
    path = f"/api/v1/statements/{first['id']}"
    fixed = await ctx.client.post(path + "/submit", json={"revision": 1})
    assert fixed.status_code == 200
    if confirmed:
        await confirm_local_exchange(ctx, first["id"])
    # Старый ключ возвращает прежний результат, не перезаписывая текущий снимок.
    assert (await prepare(ctx, original_key))["fixed_at"] is None
    assert (await ctx.client.get(path)).json()["fixed_at"] == fixed.json()["fixed_at"]
    incoming = (
        draft
        if change == "stale_draft"
        else SourceStatement.model_validate(
            {k: v for k, v in fixed.json().items() if k not in {"id", "imported_at"}}
        )
    )
    if change == "rating":
        incoming.rows[0].current_rating = "2"
    elif change == "student":
        incoming.rows[0].student_id = uuid4()
    elif change == "version":
        incoming.version += 1
    ctx.source.snapshot = incoming
    before = await state(ctx, first["id"])
    key = uuid4()
    response = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(key)},
        json={"source_guid": str(incoming.source_guid), "revision": incoming.version},
    )
    assert response.status_code == 409 and response.json()["code"] == "statement_fixed_conflict"
    assert await state(ctx, first["id"]) == before
    for suffix, method in [("", "patch"), ("/refresh-rating", "post")]:
        denied = await getattr(ctx.client, method)(path + suffix, json={"revision": 1})
        assert denied.status_code == 403 and denied.json()["code"] == "statement_closed"
    denied = await ctx.client.post(
        f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
        json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
    )
    assert denied.status_code == 403 and denied.json()["code"] == "statement_closed"
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementImportRequest)
                .where(StatementImportRequest.key == key)
            )
            == 0
        )


@pytest.mark.parametrize("role", ["teacher", "admin"])
@pytest.mark.parametrize("action", ["fill", "refresh-rating"])
@pytest.mark.parametrize("closed_by", ["source_status", "closed_at"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("version", [1, 2])
async def test_closed_peer_blocks_only_outcome_mutations(
    statements_api, role, action, closed_by, reverse, version
):
    ctx = statements_api
    draft = ctx.source.snapshot.model_copy(deep=True)
    closed = draft.model_copy(update={"source_guid": uuid4(), "version": version}, deep=True)
    setattr(closed, closed_by, "closed" if closed_by == "source_status" else datetime.now(UTC))
    ids = {}
    for label, snapshot in (
        [("closed", closed), ("draft", draft)] if not reverse else [("draft", draft), ("closed", closed)]
    ):
        ctx.source.snapshot = snapshot
        ids[label] = (await prepare(ctx))["id"]
    ctx.user["current"] = User(str(ctx.actor), "test", (role,))
    policy = AsyncMock(side_effect=AssertionError("Закрытый период не передаётся политике правки"))
    app.state.statement_policy = SimpleNamespace(apply=policy)
    before = await state(ctx, ids["draft"])
    path = f"/api/v1/statements/{ids['draft']}"
    response = await (
        ctx.client.patch(path, json={"revision": 1})
        if action == "fill"
        else ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    )
    assert response.status_code == 403 and response.json()["code"] == "statement_closed"
    policy.assert_not_awaited()
    assert await state(ctx, ids["draft"]) == before
    if role == "admin":
        repeated = await ctx.client.post(
            f"/api/v1/statements/{ids['closed']}/close", json={"revision": version}
        )
        assert repeated.status_code == 409 and repeated.json()["code"] == "statement_already_closed"


@pytest.mark.parametrize("action", ["fill", "refresh-rating"])
async def test_closed_other_period_does_not_block_open_statement(statements_api, action):
    ctx = statements_api
    ctx.source.snapshot.closed_at = datetime.now(UTC)
    await prepare(ctx)
    period = uuid4()
    async with ctx.sessions.begin() as session:
        await session.execute(update(Offering).where(Offering.id == ctx.offering_id).values(period_id=period))
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={"source_guid": uuid4(), "period_id": period, "closed_at": None}
    )
    first = await prepare(ctx)

    async def apply(user, current, action, data):
        current.rows[0].final_mark = "2"
        return StatementDecision(current)

    app.state.statement_policy = SimpleNamespace(apply=apply)
    app.state.statement_rating = SimpleNamespace(
        refresh=AsyncMock(side_effect=lambda current, **kwargs: current)
    )
    path = f"/api/v1/statements/{first['id']}"
    response = await (
        ctx.client.patch(path, json={"revision": 1})
        if action == "fill"
        else ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    )
    assert response.status_code == 200 and response.json()["rows"][0]["final_mark"] == "2"


async def test_plain_draft_reimport_still_updates_results(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    ctx.source.snapshot.rows[0].final_mark = "2"
    again = await prepare(ctx)
    assert again["id"] == first["id"] and again["version"] == first["version"]
    assert again["rows"][0]["final_mark"] == "2" and again["fixed_at"] is None


async def test_import_waits_for_concurrent_submit_and_rejects_stale_draft(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    before_counts = (await state(ctx, first["id"]))[1]
    entered, release = asyncio.Event(), asyncio.Event()

    async def apply(user, current, action, data):
        decision = await ExplicitTestPolicy().apply(user, current, action, data)
        entered.set()
        await release.wait()
        return decision

    app.state.statement_policy = SimpleNamespace(apply=apply)
    path = f"/api/v1/statements/{first['id']}"
    submit = asyncio.create_task(ctx.client.post(path + "/submit", json={"revision": 1}))
    await asyncio.wait_for(entered.wait(), 3)
    key = uuid4()
    imported = asyncio.create_task(
        ctx.client.post(
            "/api/v1/statements",
            headers={"Idempotency-Key": str(key)},
            json={"source_guid": first["source_guid"], "revision": 1},
        )
    )
    try:
        await asyncio.sleep(0.1)
        assert not imported.done()
    finally:
        release.set()
    fixed, conflict = await asyncio.wait_for(asyncio.gather(submit, imported), 5)
    assert fixed.status_code == 200 and conflict.status_code == 409
    assert conflict.json()["code"] == "statement_fixed_conflict"
    saved, counts = await state(ctx, first["id"])
    saved_card = (await ctx.client.get(path)).json()
    assert saved_card["fixed_at"] is not None and saved_card["rows"] == first["rows"]
    assert counts == tuple(value + 1 for value in before_counts)


@pytest.mark.parametrize("action", ["fill", "refresh-rating"])
async def test_outcome_mutation_waits_for_parallel_peer_close(statements_api, action):
    ctx = statements_api
    draft = ctx.source.snapshot.model_copy(deep=True)
    ctx.source.snapshot = draft.model_copy(
        update={"fixed_at": datetime.now(UTC), "signed_at": datetime.now(UTC), "signature_observed": True},
        deep=True,
    )
    signed = await prepare(ctx)
    ctx.source.snapshot = draft.model_copy(update={"source_guid": uuid4()}, deep=True)
    target = await prepare(ctx)
    ctx.user["current"] = User(str(ctx.actor), "test", ("admin",))
    entered, release = asyncio.Event(), asyncio.Event()

    async def apply(user, current, action, data):
        assert action == "close"
        decision = await ExplicitTestPolicy().apply(user, current, action, data)
        entered.set()
        await release.wait()
        return decision

    app.state.statement_policy = SimpleNamespace(apply=apply)
    before, counts = await state(ctx, target["id"])
    closing = asyncio.create_task(
        ctx.client.post(f"/api/v1/statements/{signed['id']}/close", json={"revision": 1})
    )
    await asyncio.wait_for(entered.wait(), 3)
    path = f"/api/v1/statements/{target['id']}"
    editing = asyncio.create_task(
        ctx.client.patch(path, json={"revision": 1})
        if action == "fill"
        else ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    )
    try:
        await asyncio.sleep(0.1)
        assert not editing.done()
    finally:
        release.set()
    closed, denied = await asyncio.wait_for(asyncio.gather(closing, editing), 5)
    assert closed.status_code == 200 and denied.status_code == 403
    assert denied.json()["code"] == "statement_closed"
    after, after_counts = await state(ctx, target["id"])
    assert after == before and after_counts == tuple(value + 1 for value in counts)


@pytest.mark.parametrize(
    "initial,incoming",
    [
        ("formed", "draft"),
        ("signed", "draft"),
        ("signed", "formed"),
        ("formed", "unmapped"),
        ("signed", "unmapped"),
    ],
)
@pytest.mark.parametrize("confirmed", [False, True])
async def test_reimport_cannot_remove_stage_without_dates(statements_api, initial, incoming, confirmed):
    """Не снимать защитную стадию изменением кода при непрочитанных датах."""
    ctx = statements_api
    ctx.source.snapshot.source_status = "draft" if initial == "formed" else "formed"
    imported = await prepare(ctx)

    async def apply(user, current, action, data):
        return StatementDecision(
            current.model_copy(update={"source_status": initial}),
            "statement.formed" if initial == "formed" else None,
        )

    app.state.statement_policy = SimpleNamespace(apply=apply)
    action = "submit" if initial == "formed" else "sign"
    transition = await ctx.client.post(f"/api/v1/statements/{imported['id']}/{action}", json={"revision": 1})
    assert transition.status_code == 200
    first = transition.json()
    ctx.source.snapshot.source_status = initial
    assert first["fixed_at"] is first["signed_at"] is None
    assert first["signed_by"] is None and first["signature_stub"] is False
    before_counts = (await state(ctx, first["id"]))[1]
    repeated = await prepare(ctx)
    assert repeated["source_status"] == initial and repeated["rows"] == first["rows"]
    assert (await state(ctx, first["id"]))[1] == before_counts
    ctx.source.snapshot.number = "Уточнённый номер"
    assert (await prepare(ctx))["source_status"] == initial
    async with ctx.sessions() as session:
        outgoing = await session.scalar(
            select(TandemOutbox).where(
                TandemOutbox.source_table == "statement", TandemOutbox.record_id == first["id"]
            )
        )
        assert outgoing is not None and outgoing.delivered_at is None
    if confirmed:
        await confirm_local_exchange(ctx, first["id"])
    before = await state(ctx, first["id"])
    ctx.source.snapshot.source_status = incoming
    key = uuid4()
    response = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(key)},
        json={"source_guid": first["source_guid"], "revision": 1},
    )
    if incoming == "unmapped":
        assert response.status_code == 201, response.text
        imported = response.json()
        assert imported["source_status"] == incoming and imported["workflow_state"] == initial
        assert imported["rows"] == repeated["rows"]
        assert imported["version"] == before[0]["version"]
        assert imported["fixed_at"] is imported["signed_at"] is None
        assert imported["signed_by"] is None and imported["signature_stub"] is False
        async with ctx.sessions() as session:
            record = await session.get(Statement, UUID(first["id"]))
            assert record.status == initial
        protected = await state(ctx, first["id"])
        assert protected[1][0] == before[1][0] + 1
        assert protected[1][1:] == before[1][1:]
        for method, suffix, body in [
            ("PATCH", "", {"revision": 1, "rows": [{"source_slot_id": "10", "final_mark": "4"}]}),
            ("POST", "/refresh-rating", {"revision": 1}),
            ("POST", "/submit", {"revision": 1}),
        ]:
            denied = await ctx.client.request(method, f"/api/v1/statements/{first['id']}" + suffix, json=body)
            assert denied.status_code == 403 and denied.json()["code"] == "statement_closed"
        journal = await ctx.client.post(
            f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]},
        )
        assert journal.status_code == 403 and journal.json()["code"] == "statement_closed"
        assert await state(ctx, first["id"]) == protected
    else:
        assert response.status_code == 409
        assert response.json()["code"] == (
            "statement_signature_conflict" if initial == "signed" else "statement_fixed_conflict"
        )
        assert await state(ctx, first["id"]) == before
    async with ctx.sessions() as session:
        assert await session.scalar(
            select(func.count()).select_from(StatementImportRequest).where(StatementImportRequest.key == key)
        ) == (1 if incoming == "unmapped" else 0)


@pytest.mark.parametrize(
    "initial,target,dated",
    [
        ("formed", "signed", False),
        ("formed", "closed", False),
        ("signed", "closed", False),
        ("formed", "unmapped", True),
        ("signed", "unmapped", True),
    ],
)
async def test_reimport_keeps_stage_progression_and_confirmed_closure(statements_api, initial, target, dated):
    """Принять подтверждённое продвижение без снятия защиты и без обратного обмена."""
    ctx = statements_api
    ctx.source.snapshot.source_status = initial
    first = await prepare(ctx)
    ctx.source.snapshot.source_status = target
    if dated:
        ctx.source.snapshot.closed_at = datetime.now(UTC)
    before_counts = (await state(ctx, first["id"]))[1]
    result = await prepare(ctx)
    assert result["id"] == first["id"] and result["source_status"] == target
    assert result["rows"] == first["rows"] and result["fixed_at"] is None
    after, counts = await state(ctx, first["id"])
    assert counts == (before_counts[0] + 1, before_counts[1], before_counts[2])
    async with ctx.sessions() as session:
        record = await session.get(Statement, UUID(first["id"]))
        assert record.status == ("closed" if dated else target)
    assert (after["closed_at"] is not None) is dated


@pytest.mark.parametrize("mismatch", [None, "journal", "wpe_id", "wpe_guid", "period"])
async def test_imported_slot_proof_controls_http_and_cli_calculation(
    rating_world, tmp_path, monkeypatch, capsys, mismatch
):
    import os
    import sys
    from copy import deepcopy

    from pydantic import SecretStr
    from test_statement_workflow_postgres import _install_reader, _master_boundary_state

    from app.core.config import settings
    from app.integrations.access import AccessClient
    from app.services.statement_policy import StatementWorkflowPolicy
    from scripts import check_statement_bindings

    w, ctx = rating_world, rating_world.ctx
    app.state.statement_policy = StatementWorkflowPolicy(AccessClient(ctx.provider))
    if mismatch == "journal":
        ctx.import_identity["source_journal_guid"] = str(uuid4())
    elif mismatch == "period":
        ctx.import_identity["source_period_guid"] = str(uuid4())
    elif mismatch == "wpe_id":
        slot = ctx.import_identity["slots"]["10"]
        slot["source_wpe_id"] = str(int(slot["source_wpe_id"]) + 1)
    elif mismatch == "wpe_guid":
        ctx.import_identity["slots"]["10"]["source_wpe_guid"] = str(uuid4())
    current = ctx.source.snapshot.model_dump(mode="json")
    current["rows"][0]["final_points"] = 6
    _, source_binding, source_file = await _install_reader(ctx, tmp_path, current, "noMark")
    original_binding = deepcopy(source_binding)
    transport = app.state.statement_source._client
    transport.close = AsyncMock()
    imported = await prepare(ctx)
    path = f"/api/v1/statements/{imported['id']}"
    async with ctx.sessions() as session:
        proof = (await session.get(Statement, UUID(imported["id"]))).source_identity_hash
        assert proof is not None and len(proof) == 64
    assert "source_identity_hash" not in imported
    card = await ctx.client.get(path)
    assert card.status_code == 200 and proof not in card.text
    changed = await ctx.client.patch(
        path, json={"revision": 1, "rows": [{"source_slot_id": "10", "final_points": 6}]}
    )
    assert changed.status_code == 200, changed.text
    async with ctx.sessions() as session:
        record = await session.get(Statement, UUID(imported["id"]))
        assert record.source_identity_hash == proof
    archive = await ctx.client.get(path + "/versions/1")
    assert archive.status_code == 200 and proof not in archive.text
    # Редактирование карты после импорта не изменяет сохранённое доказательство.
    source_binding["source_journal_guid"] = w.manifest["source_journal_guid"]
    source_binding["source_period_guid"] = w.manifest["source_period_guid"]
    source_binding["source_slots"]["10"].update(
        wpe_id=w.manifest["slots"]["10"]["source_wpe_id"],
        wpe_guid=w.manifest["slots"]["10"]["source_wpe_guid"],
    )
    source_file.write_text(json.dumps({imported["source_guid"]: source_binding}), encoding="utf-8")
    before = await _master_boundary_state(ctx)
    refreshed = await ctx.client.post(path + "/refresh-rating", json={"revision": 1})
    if mismatch:
        assert (
            refreshed.status_code == 503
            and refreshed.json()["code"] == "statement_rating_mapping_inconsistent"
        )
        assert await _master_boundary_state(ctx) == before
    else:
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["rows"][0]["calculation_state"] == "calculated"
        assert "source_identity_hash" not in refreshed.json()
    async with ctx.sessions() as session:
        assert (await session.get(Statement, UUID(imported["id"]))).source_identity_hash == proof
    source_file.write_text(json.dumps({imported["source_guid"]: original_binding}), encoding="utf-8")
    monkeypatch.setattr(settings, "statement_bindings_file", str(source_file))
    monkeypatch.setattr(settings, "statement_rating_bindings_file", str(w.file))
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(os.environ["LKS_STATEMENTS_TEST_DSN"]))
    monkeypatch.setattr(check_statement_bindings, "TandemClient", lambda: transport)
    monkeypatch.setattr(
        sys, "argv", ["check_statement_bindings", "--source-guid", imported["source_guid"], "--calculate"]
    )
    before_cli = await _master_boundary_state(ctx)
    capsys.readouterr()
    if mismatch:
        with pytest.raises(SystemExit) as error:
            await asyncio.to_thread(check_statement_bindings.main)
        assert error.value.code == 1
        assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
            "valid": False,
            "code": "statement_rating_mapping_inconsistent",
        }
    else:
        await asyncio.to_thread(check_statement_bindings.main)
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["calculation_checked"] is True
    assert await _master_boundary_state(ctx) == before_cli


async def test_missing_imported_slot_proof_refuses_calculation(rating_world):
    from test_statement_workflow_postgres import _master_boundary_state

    ctx = rating_world.ctx
    ctx.source.snapshot.source_identity_hash = None
    imported = await prepare(ctx)
    before = await _master_boundary_state(ctx)
    response = await ctx.client.post(
        f"/api/v1/statements/{imported['id']}/refresh-rating", json={"revision": 1}
    )
    assert response.status_code == 503 and response.json()["code"] == "statement_rating_mapping_inconsistent"
    assert await _master_boundary_state(ctx) == before
