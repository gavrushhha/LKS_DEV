"""Проверки адресатов, дедупликации и доставки событий справок на PostgreSQL."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.relay import cloud_event, relay_one
from app.events.types import NOTIFICATION_REQUESTED, SICK_LEAVE_SUBMITTED
from app.integrations.sick_leave_recipients import ConfiguredSickLeaveRecipients, FileSickLeaveDirectory
from app.models.journal import JournalStudent, Lesson, Offering
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.models.sick_leave import SickLeave, SickLeaveNotification, SickLeaveNotificationBatch
from app.services.sick_leave_notifications import prepare_one

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def notification_dsn():
    """Применить миграции только к явно выделенной тестовой PostgreSQL."""
    dsn = os.getenv("LKS_SICK_LEAVE_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна PostgreSQL в LKS_SICK_LEAVE_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and (url.database or "").endswith("_test")
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[2],
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    return dsn


@pytest.fixture
async def notifications(notification_dsn, tmp_path):
    """Создать собственную группу, назначения и пограничные занятия с настоящими commit."""
    engine = create_async_engine(notification_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    group, other_group = [str(uuid4().int % 10**18) for _ in range(2)]
    student, curator, dean, teacher, outsider = [uuid4() for _ in range(5)]
    doc = SickLeave(
        id=uuid4(),
        student_id=student,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 3),
        status="submitted",
        consent_at=datetime.now(UTC),
        file_id=uuid4(),
        note="Медицинская заметка не для уведомлений",
    )
    offerings, lessons = [], []
    for recipient, scope, day in [
        (curator, group, 1),
        (teacher, group, 3),
        (teacher, group, 2),
        (outsider, other_group, 2),
        (outsider, group, 4),
        (outsider, group, None),
    ]:
        offering = Offering(
            id=uuid4(), curriculum_unit_id=uuid4(), teacher_id=recipient, group_id=scope, period_id=uuid4()
        )
        offerings.append(offering)
        if day is not None:
            lessons.append(
                Lesson(
                    id=uuid4(),
                    offering_id=offering.id,
                    date=date(2026, 12, day),
                    pair_number=1,
                    lesson_type="lecture",
                    extra=True,
                )
            )
    path = tmp_path / "recipients.json"
    path.write_text(
        json.dumps(
            {
                "groups": {
                    group: {"curator_ids": [str(curator)], "deanery_ids": [str(dean), str(curator)]},
                    other_group: {"curator_ids": [str(outsider)], "deanery_ids": []},
                }
            }
        ),
        encoding="utf-8",
    )
    source = ConfiguredSickLeaveRecipients.from_file(str(path))
    async with sessions() as session, session.begin():
        session.add_all([ScheduleGroup(source_id=identifier) for identifier in (group, other_group)])
        session.add(JournalStudent(id=student, group_id=group, name="Тестовый студент"))
        session.add(doc)
        await session.flush()
        session.add_all(offerings)
        await session.flush()
        session.add_all(lessons)
        session.add(
            SickLeaveNotificationBatch(sick_leave_id=doc.id, group_id=group, queued_at=datetime.now(UTC))
        )
        await publish(session, SICK_LEAVE_SUBMITTED, str(doc.id), {"sick_leave_id": str(doc.id)})
    try:
        yield SimpleNamespace(
            sessions=sessions,
            source=source,
            path=path,
            doc=doc.id,
            student=student,
            group=group,
            other_group=other_group,
            expected={curator, dean, teacher},
            curator=curator,
            teacher=teacher,
            outsider=outsider,
            lessons=lessons,
        )
    finally:
        async with sessions() as session, session.begin():
            await session.execute(
                delete(SickLeaveNotification).where(SickLeaveNotification.sick_leave_id == doc.id)
            )
            await session.execute(
                delete(SickLeaveNotificationBatch).where(SickLeaveNotificationBatch.sick_leave_id == doc.id)
            )
            await session.execute(delete(SickLeave).where(SickLeave.id == doc.id))
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject == str(doc.id)))
            await session.execute(delete(Lesson).where(Lesson.id.in_([lesson.id for lesson in lessons])))
            await session.execute(
                delete(Offering).where(Offering.id.in_([offering.id for offering in offerings]))
            )
            await session.execute(delete(JournalStudent).where(JournalStudent.id == student))
            await session.execute(
                delete(ScheduleGroup).where(ScheduleGroup.source_id.in_([group, other_group]))
            )
        await engine.dispose()


async def notification_rows(fixture):
    """Прочитать фактически записанные адресные события из outbox."""
    async with fixture.sessions() as session:
        return list(
            await session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.subject == str(fixture.doc),
                    OutboxEvent.event_type == NOTIFICATION_REQUESTED,
                )
            )
        )


async def due_again(fixture):
    """Перевести отложенное задание в готовое без ожидания часов в тесте."""
    async with fixture.sessions() as session, session.begin():
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        batch.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)


async def test_all_expected_recipients_are_sent_without_duplicates(notifications):
    """Доставить фикстуре событий куратора, деканат и преподавателей обеих границ периода."""
    fixture = notifications
    assert await prepare_one(fixture.sessions, fixture.source)
    rows = await notification_rows(fixture)
    assert {row.data["recipient_id"] for row in rows} == {str(uid) for uid in fixture.expected}
    assert len(rows) == 3
    assert all(
        set(row.data) == {"kind", "sick_leave_id", "recipient_id", "student_id", "from", "to"} for row in rows
    )
    delivered = []

    async def send(event):
        delivered.append(json.loads(cloud_event(event)))

    while await relay_one(fixture.sessions, send):
        pass
    messages = [event for event in delivered if event["type"] == NOTIFICATION_REQUESTED]
    assert {event["data"]["recipient_id"] for event in messages} == {str(uid) for uid in fixture.expected}
    assert len(messages) == 3
    assert not await prepare_one(fixture.sessions, fixture.source)
    assert not await relay_one(fixture.sessions, send)
    assert {row.id for row in await notification_rows(fixture)} == {row.id for row in rows}


async def test_concurrent_workers_prepare_one_batch_once(notifications):
    """Разделить конкурирующие процессы блокировкой задания и не создавать повторные события."""
    fixture = notifications
    results = await asyncio.gather(*[prepare_one(fixture.sessions, fixture.source) for _ in range(4)])
    assert sum(results) == 1
    assert len(await notification_rows(fixture)) == 3


async def test_missing_group_bindings_defer_whole_batch_then_retry(notifications):
    """Сохранить отложенное задание без частичной рассылки только преподавателям."""
    fixture = notifications
    fixture.path.write_text(
        json.dumps({"groups": {fixture.other_group: {"curator_ids": [], "deanery_ids": []}}}),
        encoding="utf-8",
    )
    missing = ConfiguredSickLeaveRecipients.from_file(str(fixture.path))
    assert await prepare_one(fixture.sessions, missing)
    assert await notification_rows(fixture) == []
    assert not await prepare_one(fixture.sessions, missing)
    async with fixture.sessions() as session:
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        assert batch.planned_at is None and batch.next_attempt_at is not None
        assert batch.last_error_code == "sick_leave_group_unconfigured" and batch.attempts == 1
    await due_again(fixture)
    assert await prepare_one(fixture.sessions, fixture.source)
    assert len(await notification_rows(fixture)) == 3
    async with fixture.sessions() as session:
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        assert batch.planned_at is not None and batch.last_error_code is None and batch.attempts == 2


@pytest.mark.parametrize("database_failure", [False, True])
async def test_failure_after_first_event_rolls_back_all_recipients(
    notifications, monkeypatch, database_failure
):
    """Откатить первый записанный адресат и все события при сбое в середине подготовки."""
    fixture = notifications
    calls = 0

    async def failing_publish(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            if database_failure:
                raise IntegrityError("test", {}, Exception("test"))
            raise ApiError(503, "notification_outbox_unavailable", "Очередь недоступна")
        await publish(*args, **kwargs)

    monkeypatch.setattr("app.services.sick_leave_notifications.publish", failing_publish)
    assert await prepare_one(fixture.sessions, fixture.source)
    assert await notification_rows(fixture) == []
    async with fixture.sessions() as session:
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        assert (
            batch.last_error_code == "notification_outbox_unavailable" and batch.next_attempt_at is not None
        )
        assert not list(
            await session.scalars(
                select(SickLeaveNotification).where(
                    SickLeaveNotification.sick_leave_id == fixture.doc,
                )
            )
        )
    monkeypatch.setattr("app.services.sick_leave_notifications.publish", publish)
    await due_again(fixture)
    assert await prepare_one(fixture.sessions, fixture.source)
    assert len(await notification_rows(fixture)) == 3


async def test_worker_reloads_assignments_and_recovers_without_restart(notifications):
    """Отложить задание при недоступном файле и затем использовать изменённые назначения."""
    fixture = notifications
    source = FileSickLeaveDirectory(str(fixture.path))
    fixture.path.unlink()
    assert await prepare_one(fixture.sessions, source)
    assert await notification_rows(fixture) == []
    async with fixture.sessions() as session:
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        assert batch.last_error_code == "sick_leave_recipients_unavailable"
    new_curator = uuid4()
    fixture.path.write_text(
        json.dumps({"groups": {fixture.group: {"curator_ids": [str(new_curator)], "deanery_ids": []}}}),
        encoding="utf-8",
    )
    await due_again(fixture)
    assert await prepare_one(fixture.sessions, source)
    # Прежний куратор остаётся адресатом только потому, что также преподаёт.
    assert {row.data["recipient_id"] for row in await notification_rows(fixture)} == {
        str(uid) for uid in (fixture.curator, fixture.teacher, new_curator)
    }


async def test_group_is_frozen_at_submission(notifications):
    """Не перенаправить старую справку новой группе студента до обработки очереди."""
    fixture = notifications
    async with fixture.sessions() as session, session.begin():
        student = await session.get(JournalStudent, fixture.student)
        student.group_id = fixture.other_group
    assert await prepare_one(fixture.sessions, fixture.source)
    assert {row.data["recipient_id"] for row in await notification_rows(fixture)} == {
        str(uid) for uid in fixture.expected
    }


async def test_unknown_student_group_is_deferred_and_resolved_later(notifications):
    """Дождаться серверной проекции группы без глобальной рассылки."""
    fixture = notifications
    async with fixture.sessions() as session, session.begin():
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        batch.group_id = None
        student = await session.get(JournalStudent, fixture.student)
        student.group_id = None
    assert await prepare_one(fixture.sessions, fixture.source)
    assert await notification_rows(fixture) == []
    async with fixture.sessions() as session, session.begin():
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        assert batch.last_error_code == "sick_leave_group_unavailable"
        student = await session.get(JournalStudent, fixture.student)
        student.group_id = fixture.group
    await due_again(fixture)
    assert await prepare_one(fixture.sessions, fixture.source)
    assert len(await notification_rows(fixture)) == 3


async def test_completed_audience_does_not_expand_on_restart(notifications):
    """Не слать повторно или новым назначениям уже подготовленную справку при перезапуске."""
    fixture = notifications
    assert await prepare_one(fixture.sessions, fixture.source)
    ids = {row.id for row in await notification_rows(fixture)}
    fixture.path.write_text(
        json.dumps(
            {
                "groups": {
                    fixture.group: {
                        "curator_ids": [str(fixture.outsider)],
                        "deanery_ids": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    changed = ConfiguredSickLeaveRecipients.from_file(str(fixture.path))
    assert not await prepare_one(fixture.sessions, changed)
    assert {row.id for row in await notification_rows(fixture)} == ids


async def test_database_enforces_document_recipient_pair(notifications):
    """Сохранить уникальность адресата даже при прямой ошибочной вставке в БД."""
    fixture = notifications
    assert await prepare_one(fixture.sessions, fixture.source)
    async with fixture.sessions() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    SickLeaveNotification(
                        sick_leave_id=fixture.doc, recipient_id=next(iter(fixture.expected)), event_id=uuid4()
                    )
                )
                await session.flush()


async def test_unsubmitted_document_cannot_create_notifications(notifications):
    """Не выпускать медицинское уведомление для ошибочного задания черновика."""
    fixture = notifications
    async with fixture.sessions() as session, session.begin():
        doc = await session.get(SickLeave, fixture.doc)
        doc.status, doc.consent_at, doc.file_id = "draft", None, None
    assert await prepare_one(fixture.sessions, fixture.source)
    assert await notification_rows(fixture) == []


async def test_explicit_no_recipients_is_a_completed_empty_plan(notifications):
    """Отличить подтверждённое отсутствие адресатов от ненастроенного справочника."""
    fixture = notifications
    async with fixture.sessions() as session, session.begin():
        await session.execute(delete(Lesson).where(Lesson.id.in_([lesson.id for lesson in fixture.lessons])))
    fixture.path.write_text(
        json.dumps({"groups": {fixture.group: {"curator_ids": [], "deanery_ids": []}}}), encoding="utf-8"
    )
    source = ConfiguredSickLeaveRecipients.from_file(str(fixture.path))
    assert await prepare_one(fixture.sessions, source)
    assert await notification_rows(fixture) == []
    async with fixture.sessions() as session:
        batch = await session.get(SickLeaveNotificationBatch, fixture.doc)
        assert batch.planned_at is not None and batch.last_error_code is None
