"""Прогресс, права и транзакционные версии на PostgreSQL."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from test_gradebook_read_postgres import _headers
from test_gradebook_read_postgres import gradebook as gradebook
from test_gradebook_storage_postgres import migrated_gradebook as migrated_gradebook

from app.domain.rules import grade_etag
from app.events.types import GRADE_UPDATED, GRADEBOOK_UPDATED
from app.main import app
from app.models.gradebook import GradebookEntry, TranscriptSnapshot
from app.models.grading_scale import GradingScale
from app.models.journal import Grade, Offering
from app.models.outbox import OutboxEvent
from app.repositories.gradebook_repository import GradebookRepository
from app.repositories.journal_repository import JournalRepository
from app.repositories.statement_repository import StatementRepository
from app.schemas.statements import SourceStatement, StatementRow

pytestmark = pytest.mark.integration


@pytest.fixture
def redis_cache():
    """Подключить память вместо транспорта Redis и проверить ключи кэша."""
    data: dict[str, str] = {}
    redis = AsyncMock(spec=Redis)
    redis.get = AsyncMock(side_effect=data.get)
    redis.set = AsyncMock(side_effect=lambda key, value, **_: data.update({key: value}))
    app.state.redis = redis
    return redis


def _progress_path(gradebook):
    return gradebook.root.removesuffix("/semesters") + "/progress"


async def _plan(gradebook, disciplines, observed_at):
    async with gradebook.sessions.begin() as session:
        await GradebookRepository(session).import_projection(
            TranscriptSnapshot(
                source="tandem",
                external_id=str(gradebook.student),
                student_id=gradebook.student,
                book_number="А-001",
                source_plan_id="assigned-plan",
                plan_disciplines=disciplines,
                observed_at=observed_at,
            )
        )


async def _revision(gradebook):
    async with gradebook.sessions() as session:
        return await session.scalar(
            select(TranscriptSnapshot.progress_revision).where(
                TranscriptSnapshot.student_id == gradebook.student
            )
        )


async def test_progress_across_terms_cache_and_role_scopes(client, gradebook, redis_cache):
    """Сверить 0/50/100, раздельные области и смену ключа после обновления."""
    path = _progress_path(gradebook)
    headers = _headers("student")
    assert (await client.get(path, headers=headers)).json() == {"percent": None, "status": "plan_unavailable"}
    await _plan(gradebook, {}, gradebook.now + timedelta(seconds=1))
    assert (await client.get(path, headers=headers)).json() == {"percent": None, "status": "empty_plan"}
    await _plan(
        gradebook,
        {str(gradebook.discipline): ["exam", "project"], str(gradebook.other_discipline): ["exam"]},
        gradebook.now + timedelta(seconds=2),
    )
    initial = await client.get(path, headers=headers)
    assert initial.json() == {"percent": 0.0, "status": "available"}
    before_writes = redis_cache.set.await_count
    repeat = await client.get(path, headers=headers | {"If-None-Match": initial.headers["etag"]})
    assert repeat.status_code == 304 and redis_cache.set.await_count == before_writes
    for role in ("parent", "curator", "methodist", "admin"):
        assert (await client.get(path, headers=_headers(role))).json()["percent"] == 0.0
    for role in ("teacher", "other", "unassigned"):
        denied = await client.get(path, headers=_headers(role, **{"If-None-Match": "*"}))
        assert denied.status_code == 403 and "etag" not in denied.headers
    view = await client.get(f"{path}/offerings/{gradebook.offering}", headers=_headers("teacher"))
    assert view.status_code == 200 and "percent" not in view.json()
    assert view.json()["assessments"] == [
        {"assessment_id": str(gradebook.entry_id), "publication_state": "published", "completed": True}
    ]
    assert (
        await client.get(f"{path}/offerings/{gradebook.second_offering}", headers=_headers("teacher"))
    ).status_code == 404

    async with gradebook.sessions.begin() as session:
        await GradebookRepository(session).import_projection(
            GradebookEntry(
                **{
                    **gradebook.entry_fields,
                    "semester": 2,
                    "plan_attestation_id": "project",
                    "observed_at": gradebook.now + timedelta(seconds=3),
                },
                external_id="algebra-project",
                offering_id=None,
                publication_state="published",
                result_value="Зачтено",
                result_positive=True,
                source_result_id="project-grade",
                source_statement_id=str(uuid4()),
                source_statement_closed_at=gradebook.now,
            )
        )
    partial = await client.get(path, headers=headers | {"If-None-Match": initial.headers["etag"]})
    assert partial.status_code == 200 and partial.json()["percent"] == 50.0
    async with gradebook.sessions.begin() as session:
        await GradebookRepository(session).import_projection(
            GradebookEntry(
                **{
                    **gradebook.entry_fields,
                    "discipline_id": str(gradebook.other_discipline),
                    "discipline_name": "Физика",
                    "observed_at": gradebook.now + timedelta(seconds=4),
                },
                external_id="physics",
                offering_id=gradebook.second_offering,
                publication_state="published",
                result_value="4",
                result_positive=True,
                source_result_id="physics-grade",
                source_statement_id=str(uuid4()),
                source_statement_closed_at=gradebook.now,
            )
        )
    redis_cache.get.side_effect = RedisError
    done = await client.get(path, headers=headers | {"If-None-Match": partial.headers["etag"]})
    assert done.status_code == 200 and done.json()["percent"] == 100.0


async def test_grade_change_updates_revision_and_outbox_atomically(gradebook):
    """Сверить версии и события обычной правки оценки, включая откат."""
    current = datetime.now(UTC)
    grade_id, scale_id = uuid4(), uuid4()
    async with gradebook.sessions.begin() as session:
        session.add(GradingScale(id=scale_id, name=str(scale_id), values=["4", "5"]))
        await session.flush()
        offering = await session.get(Offering, gradebook.offering)
        offering.grading_scale_id = scale_id
        session.add(
            Grade(
                id=grade_id,
                offering_id=offering.id,
                student_id=gradebook.student,
                grade_type="current",
                value="4",
                created_by=gradebook.teacher,
                created_at=current,
                updated_at=current,
            )
        )
    before = await _revision(gradebook)
    for commit in (False, True):
        async with gradebook.sessions() as session:
            await JournalRepository(session).patch_grade(
                grade_id, gradebook.teacher, "5", None, grade_etag(grade_id, current), ("teacher",)
            )
            events = (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.event_type.in_((GRADEBOOK_UPDATED, GRADE_UPDATED)))
                )
            ).all()
            journal_change = next(event for event in events if event.subject == str(grade_id))
            gradebook_change = next(event for event in events if event.data.get("reason") == "journal_grade")
            assert journal_change.event_type == GRADE_UPDATED
            assert gradebook_change.event_type == GRADEBOOK_UPDATED
            if commit:
                await session.commit()
            else:
                await session.rollback()
                assert await _revision(gradebook) == before
    assert str(await _revision(gradebook)) == gradebook_change.data["revision"]


async def test_signed_statement_invalidates_and_only_source_close_enables_result(
    client, gradebook, redis_cache
):
    """Пересчитать процент и зачётку при сверке исходной ведомости."""
    now = gradebook.now
    await _plan(gradebook, {str(gradebook.discipline): ["exam"]}, now + timedelta(seconds=1))
    headers = _headers("student")
    path = _progress_path(gradebook)
    open_statement = SourceStatement(
        source_guid=gradebook.statement_guid,
        offering_id=gradebook.offering,
        period_id=gradebook.period,
        kind="regular",
        source_status="readyClose",
        version=1,
        discipline="Алгебра",
        period="Первый семестр",
        fixed_at=now - timedelta(hours=2),
        signed_at=now - timedelta(hours=1),
        signature_observed=True,
        rows=[
            StatementRow(
                source_slot_id="session-slot",
                student_id=gradebook.student,
                group_id=gradebook.group,
                student_name="Студент",
            )
        ],
    )
    before = await client.get(path, headers=headers)
    assert before.json()["percent"] == 100.0
    async with gradebook.sessions.begin() as session:
        await StatementRepository(session).save(open_statement, gradebook.teacher, imported=True)
    signed = await client.get(path, headers=headers | {"If-None-Match": before.headers["etag"]})
    assert signed.status_code == 200 and signed.json()["percent"] == 0.0
    transcript = await client.get(f"{gradebook.root}/1/disciplines/{gradebook.discipline}", headers=headers)
    assert transcript.json()["assessments"][0]["status_label"] == "На исправлении"
    assert transcript.json()["assessments"][0]["result"] is None

    async with gradebook.sessions.begin() as session:
        await StatementRepository(session).save(
            open_statement.model_copy(update={"source_status": "closed", "closed_at": now}),
            gradebook.teacher,
            imported=True,
        )
    closed = await client.get(path, headers=headers | {"If-None-Match": signed.headers["etag"]})
    assert closed.status_code == 200 and closed.json()["percent"] == 100.0
