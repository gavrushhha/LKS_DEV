"""Полные снимки аудита, идемпотентность и откат записей журнала на PostgreSQL."""

import os
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import event, func, or_, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import User, get_current_user
from app.integrations.access import AccessClient
from app.main import app
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, AuditRecord, Grade, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.models.tandem_outbox import TandemOutbox

pytestmark = pytest.mark.integration


@pytest.fixture
async def audited_journal(monkeypatch):
    """Подготовить данные в тестовой БД и откатить внешний контур после проверки."""
    dsn = os.getenv("LKS_T102_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите отдельную PostgreSQL в LKS_T102_TEST_DSN с миграциями")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL *_test")
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            sessions = async_sessionmaker(
                connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            teacher, student, offering, lesson, scale = [uuid4() for _ in range(5)]
            group = str(uuid4().int % 10**15 + 1)
            async with sessions.begin() as session:
                await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
                session.add(ScheduleGroup(source_id=group))
                session.add(GradingScale(id=scale, name="Тест", values=["2", "3", "4", "5"]))
                await session.flush()
                session.add(
                    Offering(
                        id=offering,
                        teacher_id=teacher,
                        curriculum_unit_id=uuid4(),
                        period_id=uuid4(),
                        group_id=group,
                        grading_scale_id=scale,
                    )
                )
                session.add(JournalStudent(id=student, group_id=group, name="Тестовый студент"))
                await session.flush()
                session.add(
                    Lesson(
                        id=lesson,
                        offering_id=offering,
                        date=date.today(),
                        pair_number=1,
                        lesson_type="practice",
                        extra=True,
                    )
                )
                await session.flush()
                await session.execute(text("SET LOCAL lks.tandem_capture = 'on'"))
            monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
            monkeypatch.setattr(
                app.state,
                "access_client",
                AccessClient(AsyncMock(has_access=AsyncMock(return_value=True))),
                raising=False,
            )
            monkeypatch.setitem(
                app.dependency_overrides,
                get_current_user,
                lambda: User(str(teacher), "teacher", ("teacher",)),
            )
            try:
                yield sessions, offering, lesson, student, teacher, group, connection
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def test_all_writers_keep_complete_before_after_and_skip_replays(client, audited_journal):
    """Пройти создание, правку и удаление с проверкой снимков каждого изменённого объекта."""
    sessions, offering, lesson, student, actor, group, _ = audited_journal
    root = f"/api/v1/journal/offerings/{offering}"
    key = {"Idempotency-Key": str(uuid4())}
    payload = {
        "items": [
            {"student_id": str(student), "lesson_id": str(lesson), "grade_type": "current", "value": "5"}
        ]
    }
    payload["items"].append({"student_id": "invalid", "grade_type": "current", "value": "5"})
    for _ in range(2):
        response = await client.post(root + "/grades:bulk", json=payload, headers=key)
        assert response.status_code == 200 and response.json()["created"] == 1
    skipped = await client.post(root + "/grades:bulk", json=payload)
    assert skipped.json()["skipped"] == 1
    payload["items"][0].update(value="4", comment="Исправление результата", weight=2)
    assert (await client.post(root + "/grades:bulk", json=payload)).json()["updated"] == 1
    (grade,) = (await client.get(root + "/grades")).json()
    changed = await client.patch(
        f"/api/v1/journal/grades/{grade['id']}", headers={"If-Match": grade["etag"]}, json={"value": "5"}
    )
    assert changed.status_code == 200
    assert (
        await client.delete(f"/api/v1/journal/grades/{grade['id']}", params={"reason": "Ошибочная запись"})
    ).status_code == 204
    attendance = {"lesson_id": str(lesson), "items": [{"student_id": str(student), "status": "present"}]}
    assert (
        await client.post(
            root + "/attendance:bulk", json=attendance, headers={"Idempotency-Key": str(uuid4())}
        )
    ).status_code == 200
    attendance["items"][0]["status"] = "late"
    for _ in range(2):
        response = await client.post(root + "/attendance:bulk", json=attendance, headers=key)
        assert response.status_code == 200
    response = await client.post(
        root + "/lessons",
        json={
            "date": date.today().isoformat(),
            "pair_number": 2,
            "lesson_type": "lab",
            "comment": "Дополнительное занятие",
        },
    )
    assert response.status_code == 201
    new_lesson = response.json()
    changed = await client.patch(
        f"/api/v1/journal/lessons/{new_lesson['id']}",
        headers={"If-Match": new_lesson["etag"]},
        json={"topic": "Новая тема"},
    )
    assert changed.status_code == 200
    unchanged = await client.patch(
        f"/api/v1/journal/lessons/{new_lesson['id']}",
        headers={"If-Match": changed.json()["etag"]},
        json={"topic": "Новая тема"},
    )
    assert unchanged.status_code == 200
    async with sessions() as session:
        records = (
            await session.scalars(
                select(AuditRecord)
                .where(AuditRecord.actor_id == actor)
                .order_by(AuditRecord.created_at, AuditRecord.id)
            )
        ).all()
        assert len(records) == 8
        for record in records:
            assert record.created_at.tzinfo is not None and record.after is not None
            for snapshot in (record.before, record.after):
                if snapshot is None:
                    continue
                assert snapshot["id"] == str(record.entity_id)
                assert snapshot["offering_id"] == str(offering) and snapshot["group_id"] == group
                if record.entity != "lesson":
                    assert snapshot["student_id"] == str(student) and snapshot["lesson_id"] == str(lesson)
        grades = [record for record in records if record.entity == "grade"]
        assert [record.action for record in grades] == ["created", "updated", "updated", "deleted"]
        assert grades[0].before is None
        assert grades[1].before["value"] == "5" and grades[1].after["value"] == "4"
        assert Decimal(grades[1].before["weight"]) == 1 and Decimal(grades[1].after["weight"]) == 2
        assert grades[2].before["value"] == "4" and grades[2].after["value"] == "5"
        assert grades[3].after["deleted_at"] and grades[3].after["reason"] == "Ошибочная запись"
        marks = [record for record in records if record.entity == "attendance"]
        assert marks[0].before is None and marks[1].before["status"] == "present"
        assert marks[1].after["status"] == "late"
        lessons = [record for record in records if record.entity == "lesson"]
        assert lessons[0].after["comment"] == "Дополнительное занятие"
        assert lessons[1].before["topic"] is None and lessons[1].after["topic"] == "Новая тема"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TandemOutbox)
                .where(TandemOutbox.record_id.in_([str(record.entity_id) for record in records]))
            )
            >= 8
        )


@pytest.mark.parametrize(
    ("entity", "field", "first", "second"),
    [("grade", "value", "4", "5"), ("attendance", "status", "present", "late")],
)
async def test_changes_to_same_record_in_one_batch_keep_order(
    client, audited_journal, entity, field, first, second
):
    """Показать создание перед обновлением, даже когда они пришли одним запросом."""
    sessions, offering, lesson, student, actor, _, _ = audited_journal
    item = {"student_id": str(student)}
    if entity == "grade":
        item.update(lesson_id=str(lesson), grade_type="current")
        route = "grades:bulk"
        body = {}
    else:
        route = "attendance:bulk"
        body = {"lesson_id": str(lesson)}
    response = await client.post(
        f"/api/v1/journal/offerings/{offering}/{route}",
        headers={"Idempotency-Key": str(uuid4())},
        json={**body, "items": [item | {field: first}, item | {field: second}]},
    )
    assert response.status_code == 200
    assert (response.json()["created"], response.json()["updated"]) == (1, 1)
    async with sessions() as session:
        created, updated = (
            await session.scalars(
                select(AuditRecord).where(AuditRecord.actor_id == actor).order_by(AuditRecord.created_at)
            )
        ).all()
    assert created.created_at < updated.created_at
    assert (created.action, updated.action) == ("created", "updated")
    assert created.entity_id == updated.entity_id
    assert created.after[field] == updated.before[field] == first
    assert updated.after[field] == second


@pytest.mark.parametrize("entity", ["lesson", "grade", "attendance"])
async def test_failed_audit_rolls_back_data_and_outgoing_event(client, audited_journal, entity):
    """Откатить данные и outbox при сбое вставки аудита для любого вида записи."""
    sessions, offering, lesson, student, actor, _, connection = audited_journal
    root = f"/api/v1/journal/offerings/{offering}"

    def reject_audit(_conn, _cursor, statement, _params, _context, _many):
        if statement.startswith("INSERT INTO education.audit_record"):
            raise RuntimeError("Сбой тестового хранилища аудита")

    event.listen(connection.sync_connection, "before_cursor_execute", reject_audit)
    try:
        if entity == "lesson":
            response = await client.post(
                root + "/lessons",
                json={
                    "date": date.today().isoformat(),
                    "pair_number": 2,
                    "lesson_type": "lab",
                    "comment": "Основание создания",
                },
            )
        elif entity == "grade":
            response = await client.post(
                root + "/grades:bulk",
                json={
                    "items": [
                        {
                            "student_id": str(student),
                            "lesson_id": str(lesson),
                            "value": "5",
                            "grade_type": "current",
                        }
                    ]
                },
            )
        else:
            response = await client.post(
                root + "/attendance:bulk",
                headers={"Idempotency-Key": str(uuid4())},
                json={"lesson_id": str(lesson), "items": [{"student_id": str(student)}]},
            )
        assert response.status_code == 500
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", reject_audit)
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(Grade).where(Grade.offering_id == offering))
            == 0
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(Attendance).where(Attendance.lesson_id == lesson)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(Lesson).where(Lesson.offering_id == offering)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.actor_id == actor)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TandemOutbox)
                .where(
                    or_(
                        TandemOutbox.payload["offering_id"].as_string() == str(offering),
                        TandemOutbox.payload["lesson_id"].as_string() == str(lesson),
                    )
                )
            )
            == 0
        )
