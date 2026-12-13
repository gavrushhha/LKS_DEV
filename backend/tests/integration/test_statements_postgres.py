"""Приёмка ведомостей через API, транзакции и блокировки PostgreSQL."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from sqlalchemy import delete, event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.events.statement_delivery import deliver_statement_event
from app.integrations.access import AccessClient
from app.integrations.statement_contracts import (
    StatementDecision,
    TransientStatementFiles,
    UnconfiguredStatementPolicy,
    UnconfiguredStatementRating,
)
from app.main import app
from app.models.grading_rules import GradingRuleSnapshot, GradingStudentSource
from app.models.grading_scale import GradingScale
from app.models.journal import (
    Attendance,
    AttendanceBulkRequestRecord,
    AuditRecord,
    BulkRequestRecord,
    Grade,
    JournalStudent,
    Lesson,
    Offering,
    Statement,
)
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.models.statement_support import (
    StatementEvent,
    StatementFile,
    StatementImportRequest,
    StatementPeriod,
    StatementRevision,
)
from app.models.tandem_outbox import TandemOutbox
from app.repositories.statement_repository import StatementRepository
from app.schemas.statements import RATING_KINDS, SourceStatement, StatementRow

pytestmark = pytest.mark.integration


@pytest.fixture
async def statements_api(monkeypatch):
    """Подготовить только синтетические ресурсы в выделенной тестовой БД."""
    dsn = os.getenv("LKS_STATEMENTS_TEST_DSN")
    if not dsn:
        pytest.skip("Требуется выделенная LKS_STATEMENTS_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and url.database.endswith("_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor, outsider, offering_id, period, student_id, scale_id = (uuid4() for _ in range(6))
    group = str(uuid4().int % 10**18)
    async with sessions.begin() as session:
        session.add(ScheduleGroup(source_id=group, title="Синтетическая группа"))
        session.add(GradingScale(id=scale_id, name=str(scale_id), values=["4", "5"]))
        await session.flush()
        session.add(JournalStudent(id=student_id, name="Тестовый Студент", group_id=group))
        session.add(
            Offering(
                id=offering_id,
                teacher_id=actor,
                period_id=period,
                group_id=group,
                grading_scale_id=scale_id,
                curriculum_unit_id=uuid4(),
            )
        )
    teacher = User(str(actor), "test", ("teacher",))
    user = {"current": teacher}
    snapshot = SourceStatement(
        source_guid=uuid4(),
        offering_id=offering_id,
        period_id=period,
        version=1,
        kind="regular",
        source_status="draft",
        discipline="Алгебра",
        period="Осень 2026",
        number="42",
        rows=[
            StatementRow(
                source_slot_id="10",
                student_id=student_id,
                student_name="Тестовый Студент",
                group_id=group,
                current_rating="35.5",
                final_mark="5",
                total="80",
            )
        ],
    )
    source = SimpleNamespace(snapshot=snapshot, calls=0)

    async def source_get(guid, **kwargs):
        source.calls += 1
        assert guid == source.snapshot.source_guid
        return source.snapshot

    source.get = source_get
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    access = AccessClient(provider)
    for key, value in {
        "db_sessions": sessions,
        "statement_source": source,
        "statement_policy": UnconfiguredStatementPolicy(),
        "statement_rating": UnconfiguredStatementRating(),
        "statement_files": TransientStatementFiles(),
    }.items():
        monkeypatch.setattr(app.state, key, value, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user["current"])
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                client=client,
                sessions=sessions,
                engine=engine,
                actor=actor,
                outsider=outsider,
                offering_id=offering_id,
                period=period,
                student_id=student_id,
                group=group,
                user=user,
                teacher=teacher,
                source=source,
                provider=provider,
            )
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == str(student_id)))
            ids = select(Statement.id).where(Statement.offering_id == offering_id)
            await session.execute(
                delete(StatementImportRequest).where(StatementImportRequest.actor_id.in_([actor, outsider]))
            )
            await session.execute(delete(StatementEvent).where(StatementEvent.statement_id.in_(ids)))
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(ids)))
            await session.execute(delete(StatementFile).where(StatementFile.statement_id.in_(ids)))
            await session.execute(delete(StatementRevision).where(StatementRevision.statement_id.in_(ids)))
            await session.execute(delete(Statement).where(Statement.offering_id == offering_id))
            lessons = select(Lesson.id).where(Lesson.offering_id == offering_id)
            grades = select(Grade.id).where(Grade.offering_id == offering_id)
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(grades)))
            attendance_ids = select(Attendance.id).where(Attendance.lesson_id.in_(lessons))
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(attendance_ids)))
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(lessons)))
            await session.execute(delete(Attendance).where(Attendance.lesson_id.in_(lessons)))
            await session.execute(
                delete(AttendanceBulkRequestRecord).where(
                    AttendanceBulkRequestRecord.offering_id == offering_id
                )
            )
            await session.execute(
                delete(BulkRequestRecord).where(BulkRequestRecord.offering_id == offering_id)
            )
            await session.execute(delete(Grade).where(Grade.offering_id == offering_id))
            await session.execute(delete(Lesson).where(Lesson.offering_id == offering_id))
            await session.execute(
                delete(GradingStudentSource).where(GradingStudentSource.offering_id == offering_id)
            )
            await session.execute(
                delete(GradingRuleSnapshot).where(GradingRuleSnapshot.offering_id == offering_id)
            )
            await session.execute(delete(StatementPeriod).where(StatementPeriod.offering_id == offering_id))
            await session.execute(delete(Offering).where(Offering.id == offering_id))
            await session.execute(delete(JournalStudent).where(JournalStudent.id == student_id))
            await session.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == group))
            await session.execute(delete(GradingScale).where(GradingScale.id == scale_id))
        await engine.dispose()


async def prepare(ctx, key=None):
    """Импортировать известную источнику ведомость через публичный POST."""
    response = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(key or uuid4())},
        json={
            "source_guid": str(ctx.source.snapshot.source_guid),
            "revision": ctx.source.snapshot.version,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_import_export_and_saved_results(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    again = await prepare(ctx)
    assert again["id"] == first["id"] and again["version"] == 1
    path = f"/api/v1/statements/{first['id']}"
    for extension, media in [("pdf", "application/pdf"), ("excel", "application/vnd.openxmlformats")]:
        response = await ctx.client.get(path + "/" + extension)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith(media)
        assert response.headers["cache-control"] == "private, no-store"
        if extension == "pdf":
            assert response.content.startswith(b"%PDF-") and b"/ToUnicode" in response.content
        else:
            sheet = load_workbook(BytesIO(response.content)).active
            strings = [str(cell.value) for row in sheet for cell in row if cell.value is not None]
            assert any("Алгебра" in s for s in strings) and "Тестовый Студент" in strings
            assert "35.5" in strings and "80" in strings
    saved = await ctx.client.get(path)
    assert saved.json()["formed_at"] is None and saved.json()["version"] == 1
    assert saved.json()["rows"][0]["current_rating"] == "35.5"
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementEvent)
                .where(StatementEvent.statement_id == UUID(first["id"]))
            )
            == 0
        )
        audits = list(
            await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == UUID(first["id"])))
        )
        assert len(audits) == 1 and audits[0].actor_id == ctx.actor
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TandemOutbox)
                .where(
                    TandemOutbox.source_table == "statement",
                    TandemOutbox.record_id == first["id"],
                )
            )
            == 0
        )


@pytest.mark.parametrize(
    "kind", ["regular", "individual", "exam_sheet", "retake_1", "retake_2", "academic_difference"]
)
async def test_all_kinds_do_not_invent_rating(statements_api, kind):
    ctx = statements_api
    rows = [
        r.model_copy(update={"current_rating": "35.5" if kind in RATING_KINDS else None})
        for r in ctx.source.snapshot.rows
    ]
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"kind": kind, "rows": rows})
    result = await prepare(ctx)
    assert result["rows"][0]["current_rating"] == ("35.5" if kind in RATING_KINDS else None)


@pytest.mark.parametrize(
    "roles,own,group,allowed",
    [
        (("student",), False, True, False),
        (("parent",), False, True, False),
        (("teacher",), True, False, True),
        (("teacher",), False, False, False),
        (("methodist",), False, False, True),
        (("admin",), False, False, True),
        (("curator",), False, True, True),
        (("curator",), False, False, False),
        (("student", "curator"), False, True, True),
        (("teacher", "curator"), False, True, True),
    ],
)
async def test_scope_card_total_and_files(statements_api, roles, own, group, allowed):
    ctx = statements_api
    first = await prepare(ctx)
    ctx.user["current"] = User(
        str(ctx.actor if own else ctx.outsider),
        "test",
        roles,
        schedule_group_ids=(ctx.group,) if group else (),
    )
    for suffix in ("", "/pdf", "/excel"):
        response = await ctx.client.get(f"/api/v1/statements/{first['id']}" + suffix)
        assert response.status_code == (200 if allowed else 403), response.text
    page = await ctx.client.get("/api/v1/statements", params={"source_status": "draft", "limit": 1})
    if set(roles) & {"teacher", "curator", "methodist", "admin"}:
        assert page.status_code == 200
        assert page.json()["total"] >= int(allowed)
        assert (
            (first["id"] in [i["id"] for i in page.json()["items"]]) == allowed
            if not set(roles) & {"admin", "methodist"}
            else True
        )
    else:
        assert page.status_code == 403


async def test_group_and_offering_access_and_revocation(statements_api):
    ctx = statements_api
    result = await prepare(ctx)
    for denied in ("group", "offering"):
        ctx.provider.has_access.side_effect = lambda user, kind, identifier, action, denied=denied: (
            kind != denied
        )
        for suffix in ("", "/pdf", "/excel"):
            response = await ctx.client.get(f"/api/v1/statements/{result['id']}" + suffix)
            assert response.status_code == 403
        page = await ctx.client.get("/api/v1/statements")
        assert result["id"] not in [i["id"] for i in page.json()["items"]]
        assert (
            await ctx.client.post(
                "/api/v1/statements",
                headers={"Idempotency-Key": str(uuid4())},
                json={"source_guid": result["source_guid"], "revision": 1},
            )
        ).status_code == 403
    ctx.provider.has_access.side_effect = OSError("недоступен")
    response = await ctx.client.get("/api/v1/statements")
    assert response.status_code == 503 and response.json()["code"] == "access_unavailable"


async def test_combined_groups_do_not_leak_and_cursor_is_stable(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    extra = ctx.source.snapshot.rows[0].model_copy(
        update={
            "source_slot_id": "11",
            "student_id": uuid4(),
            "group_id": "another-group",
        }
    )
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"rows": [*ctx.source.snapshot.rows, extra]})
    await prepare(ctx)
    ctx.user["current"] = User(
        str(ctx.outsider), "test", ("student", "curator"), schedule_group_ids=(ctx.group,)
    )
    assert (await ctx.client.get(f"/api/v1/statements/{first['id']}")).status_code == 403
    page = await ctx.client.get("/api/v1/statements")
    assert page.json()["total"] == 0
    ctx.user["current"] = ctx.teacher
    for i in range(2):
        ctx.source.snapshot = ctx.source.snapshot.model_copy(
            update={"source_guid": uuid4(), "number": str(i)}
        )
        await prepare(ctx)
    a = (await ctx.client.get("/api/v1/statements", params={"limit": 2})).json()
    b = (await ctx.client.get("/api/v1/statements", params={"limit": 2, "cursor": a["next_cursor"]})).json()
    ids = [i["id"] for i in a["items"] + b["items"]]
    assert len(ids) == len(set(ids)) == a["total"] == b["total"] == 3
    assert b["next_cursor"] is None


async def test_unknown_policy_and_known_role_forbiddance(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    base = f"/api/v1/statements/{first['id']}"
    for action in ("submit", "sign", "refresh-rating"):
        response = await ctx.client.post(base + "/" + action, json={"revision": 1})
        assert response.status_code == 503 and response.json()["code"] == "statement_policy_unavailable"
    assert (await ctx.client.post(base + "/close", json={"revision": 1})).status_code == 403
    ctx.user["current"] = User(str(ctx.outsider), "test", ("admin",))
    assert (await ctx.client.post(base + "/close", json={"revision": 1})).status_code == 503
    ctx.user["current"] = User(
        str(ctx.outsider), "test", ("teacher", "curator"), schedule_group_ids=(ctx.group,)
    )
    assert (await ctx.client.post(base + "/sign", json={"revision": 1})).status_code == 403
    assert (await ctx.client.get(f"/api/v1/statements/{uuid4()}")).status_code == 404


class ExplicitTestPolicy:
    """Только тестовая схема переходов, не норматив production."""

    async def apply(self, user, current, action, data):
        """Сформировать явно заданный тестом переход."""
        if action == "submit":
            snapshot = current.model_copy(
                update={"fixed_at": datetime.now(UTC), "formed_at": datetime.now(UTC)}
            )
            return StatementDecision(snapshot, "statement.formed")
        if action == "sign":
            return StatementDecision(
                current.model_copy(
                    update={
                        "signed_at": datetime.now(UTC),
                        "signed_by": UUID(user.id),
                        "signature_stub": True,
                    }
                )
            )
        if action == "close":
            return StatementDecision(
                current.model_copy(update={"closed_at": datetime.now(UTC)}), "statement.closed"
            )
        return StatementDecision(current)


async def test_atomic_events_delivery_and_rating_dependency(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    base = f"/api/v1/statements/{first['id']}"
    app.state.statement_policy = ExplicitTestPolicy()
    refresh = await ctx.client.post(base + "/refresh-rating", json={"revision": 1})
    assert refresh.status_code == 503 and refresh.json()["code"] == "statement_rating_unavailable"
    assert (await ctx.client.post(base + "/submit", json={"revision": 1})).status_code == 200
    assert (await ctx.client.post(base + "/sign", json={"revision": 1})).status_code == 200
    ctx.user["current"] = User(str(ctx.outsider), "test", ("admin",))
    assert (await ctx.client.post(base + "/close", json={"revision": 1})).status_code == 200
    async with ctx.sessions() as session:
        events = list(
            await session.scalars(
                select(StatementEvent)
                .where(StatementEvent.statement_id == UUID(first["id"]))
                .order_by(StatementEvent.created_at)
            )
        )
        assert [e.event_type for e in events] == ["statement.formed", "statement.closed"]
        for statement_event in events:
            assert statement_event.envelope["specversion"] == "1.0"
            assert statement_event.envelope["id"] == str(statement_event.id)
            assert statement_event.envelope["data"]["offering_id"] == str(ctx.offering_id)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(AuditRecord.entity_id == UUID(first["id"]))
            )
            == 4
        )
    publisher = AsyncMock()
    publisher.publish.side_effect = OSError("нет подтверждения")
    with pytest.raises(OSError):
        await deliver_statement_event(ctx.sessions, publisher)
    attempted_id = publisher.publish.call_args.args[0]["id"]
    publisher.publish.side_effect = None
    assert await deliver_statement_event(ctx.sessions, publisher) == "delivered"
    assert publisher.publish.call_args.args[0]["id"] == attempted_id
    assert (await ctx.client.patch(base, json={"revision": 1})).status_code == 403


@pytest.mark.parametrize(
    "locked_state", ["closed", "closed_at", "formed", "fixed_at", "signed", "signed_at", "unknown"]
)
@pytest.mark.parametrize("new_version", [1, 2])
async def test_closed_period_blocks_grade_attendance_and_replay(statements_api, locked_state, new_version):
    ctx = statements_api
    first = await prepare(ctx)
    grade_route = f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk"
    grade_body = {"items": [{"student_id": str(ctx.student_id), "value": "5", "grade_type": "current"}]}
    grade_key = {"Idempotency-Key": str(uuid4())}
    applied = await ctx.client.post(grade_route, json=grade_body, headers=grade_key)
    assert applied.status_code == 200 and applied.json()["applied"] == 1
    grade = (await ctx.client.get(grade_route.removesuffix(":bulk"))).json()[0]
    async with ctx.sessions.begin() as session:
        lesson = Lesson(
            id=uuid4(),
            offering_id=ctx.offering_id,
            date=date.today(),
            pair_number=1,
            lesson_type="practice",
            extra=False,
        )
        session.add(lesson)
    attendance_route = f"/api/v1/journal/offerings/{ctx.offering_id}/attendance:bulk"
    attendance_body = {
        "lesson_id": str(lesson.id),
        "items": [{"student_id": str(ctx.student_id), "status": "present"}],
    }
    attendance_key = {"Idempotency-Key": str(uuid4())}
    applied = await ctx.client.post(attendance_route, json=attendance_body, headers=attendance_key)
    assert applied.status_code == 200, applied.text
    changes = (
        {locked_state: datetime.now(UTC)} if locked_state.endswith("_at") else {"source_status": locked_state}
    )
    expected_status = 503 if locked_state == "unknown" else 403
    expected_code = "statement_state_unavailable" if locked_state == "unknown" else "statement_closed"
    if locked_state == "signed_at":
        changes["signature_observed"] = True
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update=changes)
    await prepare(ctx)
    # Новая незакрытая ведомость того же периода не снимает закрытие старой.
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={
            "source_guid": uuid4(),
            "closed_at": None,
            "fixed_at": None,
            "signed_at": None,
            "source_status": "draft",
            "version": new_version,
        }
    )
    await prepare(ctx)
    for role in ("teacher", "methodist", "admin"):
        ctx.user["current"] = User(str(ctx.actor), "test", (role,))
        for route, body, key in (
            (grade_route, grade_body, grade_key),
            (attendance_route, attendance_body, attendance_key),
        ):
            for headers in (key, {"Idempotency-Key": str(uuid4())}):
                response = await ctx.client.post(route, json=body, headers=headers)
                assert response.status_code == expected_status and response.json()["code"] == expected_code
    ctx.user["current"] = ctx.teacher
    grade_path = f"/api/v1/journal/grades/{grade['id']}"
    for response in (
        await ctx.client.patch(
            grade_path,
            json={"value": "4", "comment": "Причина исправления"},
            headers={"If-Match": grade["etag"]},
        ),
        await ctx.client.delete(grade_path, params={"reason": "Причина удаления"}),
        await ctx.client.post(
            f"/api/v1/journal/offerings/{ctx.offering_id}/lessons",
            json={
                "date": date.today().isoformat(),
                "pair_number": 2,
                "lesson_type": "practice",
                "extra": True,
                "comment": "Дополнительное занятие",
            },
        ),
        await ctx.client.patch(
            f"/api/v1/journal/lessons/{lesson.id}", json={"topic": "Изменение"}, headers={"If-Match": '"any"'}
        ),
    ):
        assert response.status_code == expected_status, response.text
        assert response.json()["code"] == expected_code, response.text
    saved = (await ctx.client.get(f"/api/v1/statements/{first['id']}")).json()
    assert all(
        saved[key] is not None if key.endswith("_at") else saved[key] == value
        for key, value in changes.items()
        if key != "signature_observed"
    )


async def test_import_serializes_with_journal_writer(statements_api):
    ctx = statements_api
    await prepare(ctx)
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"closed_at": datetime.now(UTC)})
    # Закрывающий импорт и каждый писатель используют один порядок блокировки offering.
    async with ctx.sessions() as session:
        async with session.begin():
            await StatementRepository(session).offering(ctx.offering_id, lock=True)
            task = asyncio.create_task(prepare(ctx))
            await asyncio.sleep(0.05)
            assert not task.done()
        result = await task
    assert result["closed_at"] is not None


@pytest.mark.parametrize("state_field", ["closed_at", "fixed_at"])
async def test_close_wins_against_waiting_writer(statements_api, state_field):
    ctx = statements_api
    await prepare(ctx)
    closed = ctx.source.snapshot.model_copy(update={state_field: datetime.now(UTC)})
    async with ctx.sessions() as session:
        async with session.begin():
            repository = StatementRepository(session)
            await repository.offering(ctx.offering_id, lock=True)
            await repository.save(closed, ctx.actor, imported=True)
            request = asyncio.create_task(
                ctx.client.post(
                    f"/api/v1/journal/offerings/{ctx.offering_id}/grades:bulk",
                    json={
                        "items": [
                            {
                                "student_id": str(ctx.student_id),
                                "value": "5",
                                "grade_type": "current",
                            }
                        ]
                    },
                    headers={"Idempotency-Key": str(uuid4())},
                )
            )
            await asyncio.sleep(0.05)
            assert not request.done()
        response = await request
    assert response.status_code == 403 and response.json()["code"] == "statement_closed"


async def test_audit_state_and_events_rollback_together(statements_api):
    ctx = statements_api
    first = await prepare(ctx)
    async with ctx.sessions() as session:
        with pytest.raises(ApiError) as error:
            async with session.begin():
                repository = StatementRepository(session)
                await repository.offering(ctx.offering_id, lock=True)
                changed = ctx.source.snapshot.model_copy(update={"fixed_at": datetime.now(UTC)})
                await repository.save(changed, ctx.actor, imported=False, event_type="unknown.event")
        assert error.value.code == "statement_event_unavailable"
    saved = await ctx.client.get(f"/api/v1/statements/{first['id']}")
    assert saved.json()["fixed_at"] is None
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementEvent)
                .where(StatementEvent.statement_id == UUID(first["id"]))
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(AuditRecord.entity_id == UUID(first["id"]))
            )
            == 1
        )


async def test_import_key_missing_replay_conflict_and_ttl(statements_api):
    ctx = statements_api
    key = uuid4()
    body = {"source_guid": str(ctx.source.snapshot.source_guid), "revision": 1}
    missing = await ctx.client.post("/api/v1/statements", json=body)
    assert missing.status_code == 400
    first = await prepare(ctx, key)
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"version": 2, "number": "новая"})
    replay = await ctx.client.post("/api/v1/statements", json=body, headers={"Idempotency-Key": str(key)})
    assert replay.status_code == 201 and replay.json() == first and ctx.source.calls == 1
    conflict = await ctx.client.post(
        "/api/v1/statements", json=body | {"revision": 2}, headers={"Idempotency-Key": str(key)}
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"
    assert ctx.source.calls == 1
    async with ctx.sessions.begin() as session:
        reservation = await session.get(StatementImportRequest, (key, ctx.actor))
        assert (
            timedelta(hours=23, minutes=59)
            < reservation.expires_at - datetime.now(UTC)
            <= timedelta(hours=24)
        )
        reservation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    renewed = await prepare(ctx, key)
    assert renewed["version"] == 2 and renewed["number"] == "новая" and ctx.source.calls == 2


async def test_import_parallel_replay_rechecks_resource_rights(statements_api):
    ctx = statements_api
    key = uuid4()
    first, parallel = await asyncio.gather(prepare(ctx, key), prepare(ctx, key))
    assert first == parallel and ctx.source.calls == 1
    ctx.source.get = AsyncMock(side_effect=AssertionError("Повтор не должен читать источник"))
    body = {"source_guid": first["source_guid"], "revision": 1}
    for denied in ("group", "offering"):
        ctx.provider.has_access.side_effect = lambda user, kind, identifier, action, denied=denied: (
            kind != denied
        )
        replay = await ctx.client.post("/api/v1/statements", json=body, headers={"Idempotency-Key": str(key)})
        assert replay.status_code == 403 and replay.json()["code"] == "insufficient_scope"
    ctx.provider.has_access.side_effect = OSError("нет access")
    replay = await ctx.client.post("/api/v1/statements", json=body, headers={"Idempotency-Key": str(key)})
    assert replay.status_code == 503 and replay.json()["code"] == "access_unavailable"
    ctx.source.get.assert_not_awaited()


async def test_import_reservation_and_data_rollback_together(statements_api, monkeypatch):
    ctx = statements_api
    key = uuid4()
    saved_ids = []
    original = StatementRepository.save

    async def failing_save(repository, *args, **kwargs):
        record = await original(repository, *args, **kwargs)
        saved_ids.append(record.id)
        raise ApiError(503, "test_write_failure", "Проверка отката")

    monkeypatch.setattr(StatementRepository, "save", failing_save)
    result = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(key)},
        json={
            "source_guid": str(ctx.source.snapshot.source_guid),
            "revision": 1,
        },
    )
    assert result.status_code == 503
    async with ctx.sessions() as session:
        assert await session.get(StatementImportRequest, (key, ctx.actor)) is None
        assert await session.get(Statement, saved_ids[0]) is None
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity_id == saved_ids[0])
            )
            == 0
        )


@pytest.mark.parametrize("action", ["fill", "submit", "sign", "refresh-rating"])
@pytest.mark.parametrize("closed_marker", ["source_status", "closed_at"])
async def test_nonclose_adapter_cannot_close_before_any_write(
    statements_api, monkeypatch, action, closed_marker
):
    ctx = statements_api
    first = await prepare(ctx)
    value = "closed" if closed_marker == "source_status" else datetime.now(UTC)
    bad = ctx.source.snapshot.model_copy(update={closed_marker: value})
    app.state.statement_policy = SimpleNamespace(
        apply=AsyncMock(return_value=StatementDecision(bad, "statement.closed"))
    )
    app.state.statement_rating = SimpleNamespace(
        refresh=AsyncMock(side_effect=lambda snapshot, **kwargs: snapshot)
    )
    writer = AsyncMock(side_effect=AssertionError("Адаптер не должен доходить до записи"))
    monkeypatch.setattr(StatementRepository, "save", writer)
    path = f"/api/v1/statements/{first['id']}"
    response = (
        await ctx.client.patch(path, json={"revision": 1})
        if action == "fill"
        else await ctx.client.post(path + "/" + action, json={"revision": 1})
    )
    assert response.status_code == 503 and response.json()["code"] == "statement_policy_invalid"
    writer.assert_not_awaited()
    saved = (await ctx.client.get(path)).json()
    assert saved["source_status"] == "draft" and saved["closed_at"] is None
    async with ctx.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(AuditRecord.entity_id == UUID(first["id"]))
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StatementEvent)
                .where(StatementEvent.statement_id == UUID(first["id"]))
            )
            == 0
        )


async def test_api_metadata_uses_utc_preserving_instant(statements_api):
    ctx = statements_api
    source_time = datetime(2026, 12, 12, tzinfo=timezone(timedelta(hours=3)))
    ctx.source.snapshot = ctx.source.snapshot.model_copy(
        update={"formed_at": source_time, "fixed_at": source_time}
    )
    first = await prepare(ctx)
    assert first["formed_at"] == first["fixed_at"] == "2026-12-11T21:00:00Z"
    assert first["imported_at"].endswith("Z")
    card = (await ctx.client.get(f"/api/v1/statements/{first['id']}")).json()
    assert card["formed_at"] == first["formed_at"]


async def test_sql_scope_filters_before_materializing_foreign_rows(statements_api):
    ctx = statements_api
    own = await prepare(ctx)
    foreign_offering = uuid4()
    foreign_guid = uuid4()
    async with ctx.sessions.begin() as session:
        session.add(
            Offering(
                id=foreign_offering,
                teacher_id=ctx.outsider,
                period_id=ctx.period,
                curriculum_unit_id=uuid4(),
                group_id=ctx.group,
            )
        )
        await session.flush()
        foreign_snapshot = ctx.source.snapshot.model_copy(
            update={"source_guid": foreign_guid, "offering_id": foreign_offering}
        )
        foreign_record = await StatementRepository(session).save(foreign_snapshot, ctx.actor, imported=True)
        foreign_id = foreign_record.id
    loaded = []
    queries = []

    def record_load(target, context):
        loaded.append(target.id)

    def record_query(connection, cursor, statement, parameters, context, executemany):
        if "SELECT education.statement." in statement:
            queries.append(statement)

    event.listen(Statement, "load", record_load)
    event.listen(ctx.engine.sync_engine, "before_cursor_execute", record_query)
    try:
        for roles in (("teacher",), ("teacher", "student")):
            loaded.clear()
            ctx.user["current"] = User(str(ctx.actor), "test", roles, schedule_group_ids=(ctx.group,))
            response = await ctx.client.get("/api/v1/statements", params={"limit": 1})
            assert response.status_code == 200 and response.json()["total"] == 1
            assert [i["id"] for i in response.json()["items"]] == [own["id"]]
            assert foreign_id not in loaded and UUID(own["id"]) in loaded
        assert queries and all(
            "JOIN education.offering" in query and "offering.teacher_id =" in query for query in queries
        )
        ctx.user["current"] = User(
            str(ctx.actor), "test", ("teacher", "curator"), schedule_group_ids=(ctx.group,)
        )
        response = await ctx.client.get("/api/v1/statements", params={"limit": 1})
        assert response.status_code == 200 and response.json()["total"] == 2
        ctx.provider.has_access.side_effect = lambda user, kind, identifier, action: kind != "group"
        response = await ctx.client.get("/api/v1/statements", params={"limit": 1})
        assert response.status_code == 200 and response.json()["total"] == 0
    finally:
        event.remove(Statement, "load", record_load)
        event.remove(ctx.engine.sync_engine, "before_cursor_execute", record_query)
        async with ctx.sessions.begin() as session:
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id == foreign_id))
            await session.execute(delete(Statement).where(Statement.id == foreign_id))
            await session.execute(delete(Offering).where(Offering.id == foreign_offering))


@pytest.mark.parametrize("length", [32, 33, 64, 65])
async def test_source_status_boundaries_on_postgres(statements_api, length):
    ctx = statements_api
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"source_status": "s" * length})
    response = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={
            "source_guid": str(ctx.source.snapshot.source_guid),
            "revision": 1,
        },
    )
    if length <= 64:
        assert response.status_code == 201, response.text
        async with ctx.sessions() as session:
            record = await session.get(Statement, UUID(response.json()["id"]))
            assert record.status == record.source_status == "s" * length
    else:
        assert response.status_code == 503 and response.json()["code"] == "statement_source_invalid"


@pytest.mark.parametrize("exchange_confirmed", [False, True])
async def test_unread_signature_survives_reimport_and_confirmed_absence_conflicts(
    statements_api, exchange_confirmed
):
    ctx = statements_api
    ctx.source.snapshot.fixed_at = datetime.now(UTC)
    first = await prepare(ctx)
    signed_at = datetime.now(UTC)

    async def sign(user, current, action, data):
        assert action == "sign"
        return StatementDecision(
            current.model_copy(
                update={
                    "signed_at": signed_at,
                    "signed_by": ctx.actor,
                    "signature_stub": True,
                }
            )
        )

    app.state.statement_policy = SimpleNamespace(apply=sign)
    path = f"/api/v1/statements/{first['id']}"
    signed = await ctx.client.post(path + "/sign", json={"revision": 1})
    assert signed.status_code == 200 and signed.json()["signature_stub"] is True
    async with ctx.sessions.begin() as session:
        outgoing = list(
            await session.scalars(
                select(TandemOutbox).where(
                    TandemOutbox.source_table == "statement", TandemOutbox.record_id == first["id"]
                )
            )
        )
        assert len(outgoing) == 1
        if exchange_confirmed:
            # Только локальная имитация подтверждения: внешняя доставка не выполняется.
            outgoing[0].delivered_at = datetime.now(UTC)
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"number": "из источника"})
    imported = await prepare(ctx)
    for field in ("signed_at", "signed_by", "signature_stub"):
        assert imported[field] == signed.json()[field]
    async with ctx.sessions() as session:
        audits = list(
            await session.scalars(
                select(AuditRecord)
                .where(AuditRecord.entity_id == UUID(first["id"]))
                .order_by(AuditRecord.created_at)
            )
        )
        assert len(audits) == 3 and audits[-1].action == "imported"
        assert audits[-1].before["signed_at"] == audits[-1].after["signed_at"]
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TandemOutbox)
                .where(TandemOutbox.source_table == "statement", TandemOutbox.record_id == first["id"])
            )
            == 1
        )
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"signature_observed": True})
    conflict = await ctx.client.post(
        "/api/v1/statements",
        headers={"Idempotency-Key": str(uuid4())},
        json={
            "source_guid": first["source_guid"],
            "revision": 1,
        },
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "statement_signature_conflict"
    assert (await ctx.client.get(path)).json()["signed_at"] == signed.json()["signed_at"]


async def test_repeat_close_uses_conflict_after_current_authorization(statements_api):
    ctx = statements_api
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"closed_at": datetime.now(UTC)})
    first = await prepare(ctx)
    path = f"/api/v1/statements/{first['id']}"
    ctx.user["current"] = User(str(ctx.outsider), "test", ("admin",))
    response = await ctx.client.post(path + "/close", json={"revision": 1})
    assert response.status_code == 409 and response.json()["code"] == "statement_already_closed"
    edit = await ctx.client.patch(path, json={"revision": 1})
    assert edit.status_code == 403 and edit.json()["code"] == "statement_closed"
    ctx.user["current"] = ctx.teacher
    teacher = await ctx.client.post(path + "/close", json={"revision": 1})
    assert teacher.status_code == 403 and teacher.json()["code"] == "insufficient_scope"
    ctx.user["current"] = User(str(ctx.outsider), "test", ("admin",))
    ctx.provider.has_access.return_value = False
    denied = await ctx.client.post(path + "/close", json={"revision": 1})
    assert denied.status_code == 403 and denied.json()["code"] == "insufficient_scope"


async def test_export_persists_actual_bytes_and_worker_uses_confirm_adapter(
    statements_api, tmp_path, monkeypatch
):
    import aio_pika
    from pamqp.commands import Basic

    from app.core.config import settings
    from app.integrations.statement_files import LocalStatementFiles
    from scripts import statement_worker

    ctx = statements_api
    first = await prepare(ctx)
    app.state.statement_files = LocalStatementFiles(tmp_path)
    response = await ctx.client.get(f"/api/v1/statements/{first['id']}/pdf")
    files = list(tmp_path.rglob("*.pdf"))
    assert response.status_code == 200 and len(files) == 1
    assert files[0].read_bytes() == response.content
    app.state.statement_policy = ExplicitTestPolicy()
    assert (
        await ctx.client.post(f"/api/v1/statements/{first['id']}/submit", json={"revision": 1})
    ).status_code == 200
    exchange = AsyncMock()
    exchange.publish.return_value = Basic.Ack()
    channel = AsyncMock()
    channel.get_exchange.return_value = exchange
    connection = AsyncMock()
    connection.__aenter__.return_value = connection
    connection.channel.return_value = channel
    connector = AsyncMock(return_value=connection)
    monkeypatch.setattr(aio_pika, "connect_robust", connector)
    monkeypatch.setattr(statement_worker, "create_lks_engine", lambda dsn: ctx.engine)
    monkeypatch.setattr(settings, "statement_events_exchange", "local-test-statements")
    assert await statement_worker.run(once=True, status=True) == 0
    connector.assert_not_awaited()
    assert await statement_worker.run(once=True, status=False) == 0
    connection.channel.assert_awaited_once_with(publisher_confirms=True, on_return_raises=True)
    channel.get_exchange.assert_awaited_once_with("local-test-statements", ensure=True)
    assert exchange.publish.await_count == 1
    async with ctx.sessions() as session:
        event_row = await session.scalar(
            select(StatementEvent).where(StatementEvent.statement_id == UUID(first["id"]))
        )
        assert event_row.delivered_at is not None
        assert exchange.publish.call_args.args[0].message_id == str(event_row.id)
