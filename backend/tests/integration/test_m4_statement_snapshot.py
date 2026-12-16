"""Снимок исходного рейтинга при подготовке и чтение без повторного расчёта."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_statement_t11_postgres import rating_world as rating_world
from test_statements_postgres import prepare
from test_statements_postgres import statements_api as statements_api

from app.core.deps import User
from app.domain.brs import AVERAGE_SCRIPT, LocalControlElement
from app.main import app
from app.models.journal import Attendance, AuditRecord, Grade, Offering
from app.repositories.grading_rules import GradingRuleRepository
from app.services.grading_rule_import import GradingRuleImporter
from app.source.tandem.grading_rules import EVENTS_SQL, GradingRuleSource

pytestmark = pytest.mark.integration


async def test_first_import_keeps_source_rating_and_reads_do_not_refresh(statements_api):
    """Взять готовый рейтинг Тандема один раз и не менять его обычными просмотрами."""
    ctx = statements_api
    initial = await prepare(ctx)
    assert initial["rows"][0]["current_rating"] == "35.5"
    calls = ctx.source.calls
    changed = ctx.source.snapshot.rows[0].model_copy(update={"current_rating": "12"})
    ctx.source.snapshot = ctx.source.snapshot.model_copy(update={"rows": [changed]})
    for _ in range(3):
        response = await ctx.client.get(f"/api/v1/statements/{initial['id']}")
        assert response.status_code == 200
        assert response.json()["rows"][0]["current_rating"] == "35.5"
    assert ctx.source.calls == calls


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("status", ["absent", "late", "excused", "sick"])
async def test_archived_control_preserves_attendance_on_refresh(rating_world, local, status):
    """Сверить посещаемость и баллы сводки с явным обновлением ведомости без архивной оценки."""
    w, ctx = rating_world, rating_world.ctx
    rules = w.checked.rules
    work, load = rules.events
    controls = {}
    if local:
        controls.update(
            events=(load,),
            local_controls=(
                LocalControlElement(
                    id=uuid4(),
                    lesson_id=w.lessons[0],
                    name="Контрольная",
                    module_id=work.module_id,
                    archived=True,
                    weight=50,
                ),
            ),
        )
    else:
        controls.update(archived_controls=(work.source_event_guid,))
    coefficients = rules.coefficients.model_copy(update={"attendance_weight": 20, "answer_weight": 30})
    archived = rules.model_copy(
        update=controls
        | {"origin": "local_approved", "local_revision_id": uuid4(), "coefficients": coefficients}
    )
    async with ctx.sessions.begin() as session:
        session.add(
            Attendance(
                id=uuid4(),
                lesson_id=w.lessons[0],
                student_id=ctx.student_id,
                status=status,
                absence_valid=False,
            )
        )
        await session.execute(
            update(Attendance).where(Attendance.lesson_id == w.lessons[1]).values(status="present")
        )
        offering = await session.get(Offering, ctx.offering_id)
        checked = await GradingRuleRepository(session).save(offering, archived)
    w.manifest["rule_revision"] = checked.revision
    w.file.write_text(json.dumps({str(ctx.source.snapshot.source_guid): w.manifest}), encoding="utf-8")
    response = await ctx.client.get(f"/api/v1/journal/offerings/{ctx.offering_id}/summary")
    assert response.status_code == 200, response.text
    row = response.json()["students"][0]
    assert row["grades_count"] == 1 and row["avg"] == 4
    assert row["absences"] == int(status == "absent") and row["lates"] == int(status == "late")
    assert row["attendance_percent"] == (50 if status == "absent" else 100)
    assert row["brs_points"] == (2.2 if status == "absent" else 3.2)
    first = await prepare(ctx)
    assert first["rows"][0]["current_rating"] == "35.5"
    refreshed = await ctx.client.post(
        f"/api/v1/statements/{first['id']}/refresh-rating", json={"revision": 1}
    )
    assert refreshed.status_code == 200, refreshed.text
    assert float(refreshed.json()["rows"][0]["current_rating"]) == row["brs_points"]


@pytest.fixture
async def grading_world(rating_world, monkeypatch):
    """Изолировать историю настроек и ведомости одной откатываемой транзакцией."""
    ctx = rating_world.ctx
    async with ctx.engine.connect() as conn:
        transaction = await conn.begin()
        sessions = async_sessionmaker(conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
        with monkeypatch.context() as patch:
            patch.setattr(ctx, "sessions", sessions)
            original = app.state.db_sessions
            app.state.db_sessions = sessions
            try:
                yield rating_world
            finally:
                app.state.db_sessions = original
                await transaction.rollback()


@pytest.mark.parametrize("rating_world", [AVERAGE_SCRIPT], indirect=True)
@pytest.mark.parametrize("remove_bound", [False, True])
async def test_refresh_after_unbound_archived_event_disappears(grading_world, remove_bound):
    """Удалить из новой формулы только исчезнувший архив без урока и проверить обновление ведомости."""
    w, ctx = grading_world, grading_world.ctx
    journal = f"/api/v1/journal/offerings/{ctx.offering_id}"
    scheme = journal + "/grading-scheme"
    async with ctx.sessions() as session:
        scale_id = (await session.get(Offering, ctx.offering_id)).grading_scale_id

    async def assign():
        ctx.user["current"] = ctx.teacher
        response = await ctx.client.post(scheme, json={"scale_id": str(scale_id)})
        assert response.status_code == 200, response.text
        return response.json()["revision_id"]

    async def apply(identifier):
        body = {"revision_id": identifier}
        assert (await ctx.client.post(scheme + "/submit", json=body)).status_code == 200
        ctx.user["current"] = User(str(uuid4()), "test", ("admin",))
        for command in ("approve", "apply"):
            result = await ctx.client.post(scheme + "/" + command, json=body)
            assert result.status_code == 200, result.text

    async def refresh():
        ctx.user["current"] = ctx.teacher
        summary = await ctx.client.get(journal + "/summary")
        assert summary.status_code == 200, summary.text
        row = summary.json()["students"][0]
        w.manifest["rule_revision"] = row["rule_revision"]
        w.file.write_text(json.dumps({str(ctx.source.snapshot.source_guid): w.manifest}), encoding="utf-8")
        updated = await ctx.client.post(path, json={"revision": 1})
        assert updated.status_code == 200, updated.text
        assert updated.json()["rows"][0]["current_rating"] == "4.0"
        return row["grades_count"]

    async def reimport(links):
        async with ctx.sessions.begin() as session:
            await GradingRuleImporter(session, GradingRuleSource(w.source)).import_rules(
                ctx.offering_id, w.source.guid, links
            )

    initial = await assign()
    await apply(initial)
    ctx.user["current"] = ctx.teacher
    statement = await prepare(ctx)
    path = f"/api/v1/statements/{statement['id']}/refresh-rating"
    assert await refresh() == 2

    work, load = w.source.rows[EVENTS_SQL]
    extra = str(uuid4())
    w.source.rows[EVENTS_SQL].append(work | {"event_id": "12", "event_guid": extra})
    await reimport(w.source.links)
    ctx.user["current"] = User(str(uuid4()), "test", ("admin",))
    recalled = await ctx.client.post(
        scheme + "/recall", json={"revision_id": initial, "reason": "Новый состав"}
    )
    assert recalled.status_code == 200, recalled.text
    draft = await assign()
    bound = work["event_guid"]
    for guid in [bound, extra] if remove_bound else [extra]:
        element = scheme + "/control-elements/" + guid
        assert (await ctx.client.patch(element, json={"name": "Архивная работа"})).status_code == 200
        assert (await ctx.client.delete(element)).status_code == 200

    w.source.rows[EVENTS_SQL] = [load] if remove_bound else [work, load]
    await reimport({w.lessons[1]: w.source.event_guids[1]} if remove_bound else w.source.links)
    assert await assign() == draft
    await apply(draft)
    assert await refresh() == (1 if remove_bound else 2)
    current = (await ctx.client.get(scheme)).json()
    for payload in (current["rules"], current["revisions"][-1]):
        assert payload["archived_controls"] == ([bound] if remove_bound else [])
        assert payload["control_labels"] == ({bound: "Архивная работа"} if remove_bound else {})
    assert {e["source_event_guid"] for e in current["rules"]["events"]} == {bound, load["event_guid"]}
    async with ctx.sessions() as session:
        history = await session.scalars(
            select(AuditRecord.before).where(
                AuditRecord.entity == "grading_scheme",
                AuditRecord.entity_id == UUID(draft),
                AuditRecord.action == "assigned",
            )
        )
        assert any(
            h
            and extra in h["rules"]["archived_controls"]
            and h["rules"]["control_labels"][extra] == "Архивная работа"
            for h in history
        )
        assert await session.scalar(select(Grade.id).where(Grade.lesson_id == w.lessons[0]))
