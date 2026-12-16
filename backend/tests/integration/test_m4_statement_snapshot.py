"""Снимок исходного рейтинга при подготовке и чтение без повторного расчёта."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import update
from test_statement_t11_postgres import rating_world as rating_world
from test_statements_postgres import prepare
from test_statements_postgres import statements_api as statements_api

from app.domain.brs import LocalControlElement
from app.models.journal import Attendance, Offering
from app.repositories.grading_rules import GradingRuleRepository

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
