"""Регрессии интеграции ведомостей после подключения общей реализации БРС."""

import asyncio
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_brs_summary_postgres import MetadataSource
from test_statements_postgres import ExplicitTestPolicy, prepare
from test_statements_postgres import statements_api as _statements_api

from app.core.deps import User
from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT
from app.integrations.statement_contracts import StatementDecision
from app.main import app
from app.models.grading_rules import GradingRuleSnapshot, GradingStudentSource
from app.models.journal import Attendance, AuditRecord, Grade, Lesson, Offering, Statement
from app.models.statement_support import StatementEvent, StatementImportRequest
from app.models.tandem_outbox import TandemOutbox
from app.repositories.statement_repository import statement_snapshot
from app.services.grading_rule_import import GradingRuleImporter
from app.services.statement_rating import TandemStatementRating
from app.source.tandem.grading_rules import GradingRuleSource
from app.source.tandem.statement_reader import TandemStatementSource

statements_api = _statements_api
pytestmark = pytest.mark.integration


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
    file = tmp_path / "rating.json"
    file.write_text(json.dumps({str(ctx.source.snapshot.source_guid): manifest}), encoding="utf-8")
    app.state.statement_rating = TandemStatementRating(str(file))
    app.state.statement_policy = ExplicitTestPolicy()
    return SimpleNamespace(ctx=ctx, file=file, manifest=manifest, lessons=lessons, checked=checked)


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


@pytest.mark.parametrize("kind", ["retake_2", "academic_difference"])
async def test_refresh_excludes_two_kinds_before_calculation(rating_world, kind):
    ctx = rating_world.ctx
    ctx.source.snapshot.kind = kind
    ctx.source.snapshot.rows[0].current_rating = None
    first = await prepare(ctx)
    response = await ctx.client.post(f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1})
    assert response.status_code == 409 and response.json()["code"] == "statement_rating_not_applicable"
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
    binding = {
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
        "slots": [{"slot_id": "10", "student_id": "20", "ratings": [], "marks": []}],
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
    assert load_workbook(BytesIO(excel.content)).active["D11"].value == "5"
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
    sequential = await prepare(ctx)
    assert sequential["version"] == 1 and sequential["rows"][0]["final_mark"] == "4"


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
    binding = {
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
