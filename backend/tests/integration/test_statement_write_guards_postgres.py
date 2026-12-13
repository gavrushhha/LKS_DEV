"""Блокировки ведомости и сроки оценки на самостоятельно мигрированной PostgreSQL."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from test_brs_summary_postgres import prepared as _prepared
from test_summary_scope_postgres import HEADERS
from test_summary_scope_postgres import world as _world

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.rules import grade_etag
from app.models.journal import Attendance, AuditRecord, Grade, Lesson, Offering, Statement
from app.models.tandem_outbox import TandemOutbox
from app.repositories import journal_repository
from app.repositories.attendance_repository import AttendanceRepository
from app.repositories.journal_repository import JournalRepository
from app.schemas.attendance import AttendanceBulkItem
from app.schemas.journal import GradeBulkItem, LessonPatch
from app.services.journal_service import JournalService, _lesson_response

prepared, world = _prepared, _world
pytestmark = pytest.mark.integration


@pytest.fixture
async def writing(world):
    """Выбрать текущие локальные строки и записать контрольное время без внешних данных."""
    async with world.sessions() as session:
        offering = await session.get(Offering, world.offerings[0])
        grade = await session.scalar(select(Grade).where(Grade.student_id == world.students[0]))
        lesson = await session.get(Lesson, grade.lesson_id)
    async with world.sessions.begin() as session:
        await session.execute(text("SET LOCAL lks.tandem_capture = 'on'"))
    return SimpleNamespace(world=world, offering=offering, grade=grade, lesson=lesson)


async def write_counts(writing):
    """Посчитать предметные строки, аудит и включённый outbox перед попыткой записи."""
    async with writing.world.sessions() as session:
        return tuple(
            [
                await session.scalar(select(func.count()).select_from(model))
                for model in (Grade, Attendance, Lesson, AuditRecord, TandemOutbox)
            ]
        )


async def perform(writing, operation):
    """Вызвать реальный write-путь в транзакции без подмены репозитория."""
    async with writing.world.sessions() as session:
        repository = JournalRepository(session)
        offering, grade = writing.offering, writing.grade
        actor = offering.teacher_id
        if operation in {"bulk_create", "bulk_update"}:
            return await repository.bulk_create_grades(
                offering.id,
                actor,
                getattr(writing, "key", None) or uuid4(),
                "fingerprint",
                [
                    (
                        0,
                        GradeBulkItem(
                            student_id=writing.world.students[1]
                            if operation == "bulk_create"
                            else grade.student_id,
                            lesson_id=None if operation == "bulk_create" else grade.lesson_id,
                            grade_type="current",
                            value="3",
                            comment="Подробная причина изменения",
                        ),
                    )
                ],
                [],
                actor_roles=("teacher",),
            )
        if operation == "attendance":
            return await AttendanceRepository(session).bulk_upsert(
                offering.id,
                writing.lesson.id,
                actor,
                ("teacher",),
                getattr(writing, "key", None) or uuid4(),
                "fingerprint",
                [(0, AttendanceBulkItem(student_id=grade.student_id, status="absent"))],
                [],
            )
        async with session.begin():
            if operation == "patch":
                return await repository.patch_grade(
                    grade.id,
                    actor,
                    "3",
                    "Подробная причина изменения",
                    grade_etag(grade.id, grade.updated_at),
                    ("teacher",),
                )
            if operation == "delete":
                return await repository.delete_grade(grade.id, actor, ("teacher",), "Причина удаления")
            if operation == "lesson_create":
                return await repository.create_lesson(
                    Lesson(
                        id=uuid4(),
                        offering_id=offering.id,
                        date=writing.lesson.date,
                        pair_number=2,
                        lesson_type="lecture",
                        topic="Новое занятие",
                    )
                )
            return await JournalService(repository).patch_lesson(
                User(str(actor), "teacher", ("teacher",)),
                writing.lesson.id,
                LessonPatch(topic="Исправление"),
                _lesson_response(writing.lesson, closed=False).etag,
            )


OPERATIONS = ("patch", "delete", "bulk_create", "bulk_update", "attendance", "lesson_create", "lesson_patch")


@pytest.mark.parametrize("status", ["formed", "signed", "closed", "unknown_source_state"])
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_fixed_statement_blocks_every_existing_write(writing, status, operation):
    """Не менять оценки, посещаемость и занятия после фиксации."""
    async with writing.world.sessions.begin() as session:
        session.add(
            Statement(
                offering_id=writing.offering.id,
                period_id=writing.offering.period_id,
                version=1,
                status=status,
                rows=[],
            )
        )
    before = await write_counts(writing)
    with pytest.raises(ApiError) as error:
        await perform(writing, operation)
    assert error.value.code == (
        "statement_state_unavailable" if status == "unknown_source_state" else "statement_closed"
    )
    assert await write_counts(writing) == before


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_returned_draft_allows_existing_writes(writing, operation):
    """Возобновить разрешённые правки только после новой явной draft-версии."""
    async with writing.world.sessions.begin() as session:
        session.add_all(
            [
                Statement(
                    offering_id=writing.offering.id,
                    period_id=writing.offering.period_id,
                    version=1,
                    status="formed",
                    rows=[],
                ),
                Statement(
                    offering_id=writing.offering.id,
                    period_id=writing.offering.period_id,
                    version=2,
                    status="draft",
                    rows=[],
                ),
            ]
        )
    result = await perform(writing, operation)
    if operation.startswith("bulk") or operation == "attendance":
        assert result.applied == 1


@pytest.mark.parametrize("operation", ["patch", "delete", "bulk_update"])
@pytest.mark.parametrize("expired", [False, True])
async def test_lessonless_grade_uses_exact_created_at_window(writing, monkeypatch, operation, expired):
    """Проверить точную границу 30 дней от created_at, не обходя её отсутствием lesson_id."""
    now = datetime.now(UTC)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(journal_repository, "datetime", clock)
    async with writing.world.sessions.begin() as session:
        await session.execute(
            update(Grade)
            .where(Grade.id == writing.grade.id)
            .values(
                lesson_id=None,
                created_at=now - timedelta(days=30, seconds=int(expired)),
            )
        )
        writing.grade.lesson_id = None
    if expired and operation != "bulk_update":
        with pytest.raises(ApiError) as error:
            await perform(writing, operation)
        assert error.value.code == "edit_window_expired"
    else:
        result = await perform(writing, operation)
        if operation == "bulk_update":
            assert (result.updated, [e.code for e in result.errors]) == (
                (0, ["edit_window_expired"]) if expired else (1, [])
            )


async def test_late_lesson_grade_explanation_is_independent_of_24_hours(writing):
    """Принять короткое непустое объяснение позднего занятия, если оценка свежая и повышается."""
    async with writing.world.sessions.begin() as session:
        await session.execute(
            update(Lesson)
            .where(Lesson.id == writing.lesson.id)
            .values(
                date=(datetime.now(UTC) - timedelta(days=31)).date(),
            )
        )
        await session.execute(update(Grade).where(Grade.id == writing.grade.id).values(value="3"))
    async with writing.world.sessions.begin() as session:
        grade = await session.get(Grade, writing.grade.id)
        changed = await JournalRepository(session).patch_grade(
            grade.id, uuid4(), "4", "Я", grade_etag(grade.id, grade.updated_at), ("methodist",)
        )
        assert changed.value == "4" and changed.comment == "Я"


@pytest.mark.parametrize("operation", ["bulk_update", "attendance"])
@pytest.mark.parametrize("status", ["formed", "signed", "closed"])
async def test_replay_cannot_bypass_later_fixation(writing, operation, status):
    """Проверить актуальное состояние до выдачи сохранённого идемпотентного результата."""
    writing.key = uuid4()
    assert (await perform(writing, operation)).updated == 1
    async with writing.world.sessions.begin() as session:
        session.add(
            Statement(
                offering_id=writing.offering.id,
                period_id=writing.offering.period_id,
                version=1,
                status=status,
                rows=[],
            )
        )
    before = await write_counts(writing)
    with pytest.raises(ApiError) as error:
        await perform(writing, operation)
    assert error.value.code == "statement_closed"
    assert await write_counts(writing) == before


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_other_offering_and_period_do_not_block_current_journal(writing, operation):
    """Читать последнюю версию точно для offering и его периода, разрешая None."""
    async with writing.world.sessions.begin() as session:
        session.add_all(
            [
                Statement(
                    offering_id=writing.offering.id, period_id=uuid4(), version=99, status="closed", rows=[]
                ),
                Statement(
                    offering_id=writing.world.offerings[1],
                    period_id=writing.offering.period_id,
                    version=100,
                    status="signed",
                    rows=[],
                ),
            ]
        )
    await perform(writing, operation)


@pytest.mark.parametrize("status", ["formed", "signed", "closed"])
async def test_summary_read_does_not_update_statement_rating(client, writing, prepared, status):
    """Сохранить J14 чтение и проекцию без пересчёта сохранённого рейтинга ведомости."""
    rows = [{"student_id": str(writing.grade.student_id), "rating": 7}]
    statement_id = uuid4()
    async with writing.world.sessions.begin() as session:
        session.add(
            Statement(
                id=statement_id,
                offering_id=writing.offering.id,
                period_id=writing.offering.period_id,
                version=1,
                status=status,
                rows=rows,
            )
        )
    writing.world.authenticate("student")
    before = await write_counts(writing)
    response = await client.get(f"/api/v1/journal/offerings/{writing.offering.id}/summary", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["students"][0]["brs_points"] == 4.1
    assert [row["student"]["id"] for row in response.json()["students"]] == [str(writing.grade.student_id)]
    async with writing.world.sessions() as session:
        assert (await session.get(Statement, statement_id)).rows == rows
    assert await write_counts(writing) == before


@pytest.mark.parametrize("reverse", [False, True])
async def test_equal_legacy_versions_do_not_choose_draft_by_row_order(writing, reverse):
    """Сохранить фиксацию при неоднозначных равных версиях legacy-истории."""
    rows = [
        Statement(
            offering_id=writing.offering.id,
            period_id=writing.offering.period_id,
            version=1,
            status=status,
            rows=[],
        )
        for status in ("formed", "draft")
    ]
    async with writing.world.sessions.begin() as session:
        session.add_all(list(reversed(rows)) if reverse else rows)
    before = await write_counts(writing)
    with pytest.raises(ApiError) as error:
        await perform(writing, "bulk_create")
    assert error.value.status_code == 403 and error.value.code == "statement_closed"
    assert await write_counts(writing) == before
