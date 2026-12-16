"""Исходящие операции в PostgreSQL с JSON-ответами локального двойника НСИ."""

import json
import os
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.integrations.access import AccessClient
from app.integrations.tandem.bindings import SOURCE_MODELS
from app.integrations.tandem.client import TandemBusClient
from app.integrations.tandem.worker import deliver_one
from app.main import app
from app.models.journal import Attendance, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.models.tandem_outbox import TandemOutbox

pytestmark = pytest.mark.integration


@pytest.fixture
async def db():
    dsn = os.getenv("LKS_M3_TEST_DSN")
    if not dsn:
        pytest.skip("Требуется отдельная тестовая PostgreSQL в LKS_M3_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("LKS_M3_TEST_DSN должна указывать на отдельную PostgreSQL *_test")
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as conn:
            tx = await conn.begin()
            try:
                # Изолировать исходные записи backfill до отката внешней транзакции.
                await conn.execute(update(TandemOutbox).values(delivered_at=func.now()))
                yield (
                    conn,
                    async_sessionmaker(
                        conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
                    ),
                )
            finally:
                await tx.rollback()
    finally:
        await engine.dispose()


async def test_migration_backfills_authored_records_once(db):
    conn, sessions = db
    revision = import_module("migrations.versions.20261208_01_tandem_outbox")

    def migrate(connection, operation):
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    # DDL и данные теста живут во внешней транзакции фикстуры.
    await conn.run_sync(migrate, revision.downgrade)
    await conn.execute(text("CREATE SCHEMA IF NOT EXISTS lks_test_fixtures"))
    group, offering, teacher, lesson = str(uuid4().int % 2**62), uuid4(), uuid4(), uuid4()
    async with sessions.begin() as session:
        session.add(ScheduleGroup(source_id=group, title="Входящая проекция"))
        await session.flush()
        offering_ids = [offering]
        if await session.get(Offering, revision._DEMO_OFFERING) is None:
            offering_ids.append(revision._DEMO_OFFERING)
        session.add_all(
            Offering(
                id=uid, period_id=uuid4(), group_id=group, curriculum_unit_id=uuid4(), teacher_id=teacher
            )
            for uid in offering_ids
        )
        await session.flush()
        session.add(
            Lesson(id=lesson, offering_id=offering, date=date.today(), pair_number=1, lesson_type="lab")
        )
    await conn.run_sync(migrate, revision.upgrade)
    ids = [str(offering), str(lesson), group, revision._DEMO_OFFERING]
    rows = (
        await conn.execute(
            select(TandemOutbox.source_table, TandemOutbox.record_id, TandemOutbox.operation)
            .where(TandemOutbox.record_id.in_(ids))
            .order_by(TandemOutbox.id)
        )
    ).all()
    assert rows == [("offering", str(offering), "insert"), ("lesson", str(lesson), "insert")]
    await conn.execute(update(Lesson).where(Lesson.id == lesson).values(topic="Изменение после миграции"))
    assert list(
        await conn.scalars(
            select(TandemOutbox.operation)
            .where(TandemOutbox.record_id == str(lesson))
            .order_by(TandemOutbox.id)
        )
    ) == [
        "insert",
        "update",
    ]


async def test_capture_transaction_rollback_noop_and_import(db):
    conn, sessions = db
    triggers = await conn.scalars(
        text("""
        SELECT event_object_table FROM information_schema.triggers
        WHERE trigger_schema='education' AND trigger_name='tandem_capture'
    """)
    )
    assert set(triggers) == set(SOURCE_MODELS)
    local_id = str(uuid4().int % 2**62)
    messages = select(TandemOutbox.operation).where(TandemOutbox.record_id == local_id)
    async with sessions() as session:
        session.add(ScheduleGroup(source_id=local_id, title="Черновик"))
        await session.flush()
        assert list(await session.scalars(messages)) == ["insert"]
        await session.rollback()
    assert not list(await conn.scalars(messages))
    async with sessions.begin() as session:
        await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        session.add(ScheduleGroup(source_id=local_id, title="Из источника"))
        await session.flush()
        await session.execute(text("SET LOCAL lks.tandem_capture = 'on'"))
        await session.execute(
            update(ScheduleGroup).where(ScheduleGroup.source_id == local_id).values(title="Из источника")
        )
    assert not list(await conn.scalars(messages))


async def test_outbox_retries_in_order_through_real_mapper_and_transport(db, tmp_path, monkeypatch):
    conn, sessions = db
    local_id = str(uuid4().int % 2**62)
    remote_id = str(uuid4())
    path = tmp_path / "bindings.json"
    path.write_text(
        json.dumps(
            {
                "schedule_group": {
                    "entity": "academicGroup",
                    "records": {local_id: {"id": remote_id}},
                    "fields": {"title": "name"},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "tandem_bus_bindings_file", str(path))

    async with sessions.begin() as session:
        group = ScheduleGroup(source_id=local_id, title="Первая")
        session.add(group)
        await session.flush()
        group.title = "Вторая"
        await session.flush()
        await session.delete(group)

    events = select(TandemOutbox).where(TandemOutbox.record_id == local_id).order_by(TandemOutbox.id)
    async with sessions() as session:
        inserted, changed, deleted = list(await session.scalars(events))
        assert [e.operation for e in (inserted, changed, deleted)] == ["insert", "update", "delete"]
        assert deleted.payload["title"] == "Вторая"

    remote = {}
    writes = []

    def respond(request):
        message = json.loads(request.content)["request"]
        record = message["body"]["entityList"][0]["academicGroup"]
        op = request.url.path.rsplit("/", 1)[-1]
        assert record["id"] == remote_id
        assert message["header"]["srcSubsystemCode"] == "lks-test"
        if op != "retrieve":
            writes.append((op, message["header"]["messageId"], record.get("name")))
            if len(writes) == 1:
                return httpx.Response(503)
            if op == "delete":
                remote.clear()
            else:
                remote.update(record)
        return httpx.Response(
            200,
            json={
                "response": {
                    "header": {"messageId": str(uuid4())},
                    "body": {"entityList": [{"academicGroup": remote}] if remote else []},
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        bus = TandemBusClient(
            http,
            base_url="https://adapter.invalid/nsirest",
            username="lks",
            password=str(uuid4()),
            source="lks-test",
            destination="nsi-test",
        )
        assert await deliver_one(sessions, bus) == "retry"
        async with sessions() as session:
            pending = await session.get(TandemOutbox, inserted.id)
            assert pending is not None and pending.payload["title"] == "Первая"
        assert await deliver_one(sessions, bus) == "idle"
        await conn.execute(
            update(TandemOutbox).where(TandemOutbox.id == inserted.id).values(next_attempt_at=func.now())
        )
        assert [await deliver_one(sessions, bus) for _ in range(3)] == ["delivered"] * 3
        assert await deliver_one(sessions, bus) == "idle"

    async with sessions() as session:
        delivered = list(await session.scalars(events))
        assert all(
            event.delivered_at and event.last_error is None and not event.payload for event in delivered
        )
        assert [event.attempts for event in delivered] == [2, 1, 1]
    assert writes == [
        ("insert", str(inserted.message_id), "Первая"),
        ("insert", str(inserted.message_id), "Первая"),
        ("update", str(changed.message_id), "Вторая"),
        ("delete", str(deleted.message_id), None),
    ]
    assert not remote


async def test_pending_grade_only_blocks_the_same_grade_type(db, tmp_path, monkeypatch):
    """Сохранить порядок оценок одного типа, пока остальные изменения пары доставляются."""
    conn, sessions = db
    lesson_id, student_id = str(uuid4()), str(uuid4())
    entity = "trJournalGroupEventStudentResult"
    refs = {"eventID": str(uuid4()), "studentID": str(uuid4())}
    remote_id = uuid4()
    path = tmp_path / "pairs.json"
    path.write_text(
        json.dumps(
            {
                "grade": {"entity": entity, "values": {"value": {"4": 4, "5": 5}}},
                "attendance": {"entity": entity, "values": {"status": {"absent": True}}},
                "result_pairs": [
                    dict(
                        lesson_id=lesson_id,
                        student_id=student_id,
                        grade_type="current",
                        id=str(remote_id),
                        **refs,
                    )
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "tandem_bus_bindings_file", str(path))

    def event(source_table, **payload):
        return TandemOutbox(
            source_table=source_table,
            record_id=str(uuid4()),
            operation="insert",
            payload=dict(lesson_id=lesson_id, student_id=student_id, **payload),
        )

    control = event("grade", grade_type="control", value="5")
    earlier_current = event("grade", grade_type="current", value="4")
    later_current = event("grade", grade_type="current", value="5")
    attendance = event("attendance", status="absent")
    earlier_current.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
    async with sessions.begin() as session:
        session.add_all([control, earlier_current, later_current, attendance])

    bus = AsyncMock(spec=TandemBusClient)
    bus.retrieve.return_value = refs
    assert await deliver_one(sessions, bus) == "retry"
    assert await deliver_one(sessions, bus) == "delivered"
    bus.send.assert_awaited_once_with(
        attendance.message_id, "update", entity, remote_id, {**refs, "absent": True}
    )
    assert await deliver_one(sessions, bus) == "idle"

    await conn.execute(
        update(TandemOutbox).where(TandemOutbox.id == earlier_current.id).values(next_attempt_at=func.now())
    )
    assert [await deliver_one(sessions, bus) for _ in range(2)] == ["delivered", "delivered"]
    assert [call.args[0] for call in bus.send.await_args_list] == [
        attendance.message_id,
        earlier_current.message_id,
        later_current.message_id,
    ]
    async with sessions() as session:
        pending = await session.get(TandemOutbox, control.id)
        assert pending is not None and pending.delivered_at is None and pending.last_error


async def test_attendance_api_replay_and_soft_delete_preserve_remote_grade(db, client, monkeypatch, tmp_path):
    conn, sessions = db
    lesson, offering, teacher, student = (uuid4() for _ in range(4))
    group = str(uuid4().int % 2**62)
    async with sessions.begin() as s:
        await s.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        s.add(ScheduleGroup(source_id=group))
        await s.flush()
        s.add(
            Offering(
                id=offering, period_id=uuid4(), group_id=group, curriculum_unit_id=uuid4(), teacher_id=teacher
            )
        )
        await s.flush()
        s.add(JournalStudent(id=student, group_id=group, name="Студент"))
        s.add(Lesson(id=lesson, offering_id=offering, date=date.today(), pair_number=1, lesson_type="lab"))
        await s.flush()
        await s.execute(text("SET LOCAL lks.tandem_capture = 'on'"))

    access = AsyncMock(spec=AccessClient)
    access.has_access.return_value = True
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "access_client", access, raising=False)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(teacher), "t", ("teacher",))
    )
    endpoint = f"/api/v1/journal/offerings/{offering}/attendance:bulk"
    body = {"lesson_id": str(lesson), "items": [{"student_id": str(student), "status": "absent"}]}
    headers = {"Idempotency-Key": str(uuid4())}
    for _ in range(2):
        response = await client.post(endpoint, json=body, headers=headers)
        assert response.status_code == 200
        assert response.json()["created"] == 1
    entity = "trJournalGroupEventStudentResult"
    reference = {"eventID": str(uuid4()), "studentID": str(uuid4())}
    existing = {"id": str(uuid4()), "gradeAsLong": "5", **reference}
    path = tmp_path / "pairs.json"
    path.write_text(
        json.dumps(
            {
                "attendance": {
                    "entity": entity,
                    "values": {"status": {"absent": True}, "delete": {"absent": None}},
                },
                "result_pairs": [
                    {
                        "lesson_id": str(lesson),
                        "student_id": str(student),
                        "grade_type": "current",
                        "id": existing["id"],
                        **reference,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "tandem_bus_bindings_file", str(path))
    applied = []

    def respond(request):
        op = request.url.path.rsplit("/", 1)[-1]
        if op != "retrieve":
            assert op == "update"
            record = json.loads(request.content)["request"]["body"]["entityList"][0][entity]
            assert record["id"] == existing["id"] and record["gradeAsLong"] == "5"
            applied.append(record["absent"])
            existing.update(record)
        return httpx.Response(
            200,
            json={
                "response": {
                    "header": {"messageId": str(uuid4())},
                    "body": {"entityList": [{entity: existing}]},
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        bus = TandemBusClient(
            http,
            base_url="https://adapter.invalid/nsirest",
            username="lks",
            password=str(uuid4()),
            source="lks-test",
            destination="nsi-test",
        )
        assert await deliver_one(sessions, bus) == "delivered"
        assert await deliver_one(sessions, bus) == "idle"
        await conn.execute(
            update(Attendance).where(Attendance.lesson_id == lesson).values(deleted_at=datetime.now(UTC))
        )
        assert await deliver_one(sessions, bus) == "delivered"
        assert await deliver_one(sessions, bus) == "idle"
    assert applied == ["1", ""]
