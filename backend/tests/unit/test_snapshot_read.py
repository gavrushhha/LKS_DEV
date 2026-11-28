"""Тесты модуля snapshot_read."""

from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.services.snapshot_read import read_schedule_snapshot, read_snapshot_links


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    for table in (
        ScheduleSnapshot.__table__,
        SnapshotScheduleEntry.__table__,
        SnapshotEntryTeacher.__table__,
        SnapshotEntryRoom.__table__,
        SnapshotEntryStudyGroup.__table__,
        SnapshotEntryDiscipline.__table__,
        SnapshotEntryAcademicGroup.__table__,
        ScheduleGroup.__table__,
        ScheduleTeacher.__table__,
        ScheduleRoom.__table__,
        ScheduleDiscipline.__table__,
        ActiveScheduleSnapshot.__table__,
    ):
        table.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


class SessionAdapter:
    def __init__(self, session):
        self.session = session

    async def execute(self, statement):
        return self.session.execute(statement)


async def read(db):
    return await read_schedule_snapshot(SessionAdapter(db), "group", 1, date(2026, 12, 7), date(2026, 12, 7))


async def test_missing_and_empty_ready_snapshot_are_distinct(db):
    assert await read(db) is None
    snapshot_id = uuid4()
    scope = "group:1:2026-12-07:2026-12-07"
    db.add(
        ScheduleSnapshot(
            id=snapshot_id,
            scope=scope,
            status="ready",
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
        )
    )
    db.add(ActiveScheduleSnapshot(scope=scope, snapshot_id=snapshot_id))
    db.commit()
    result = await read(db)
    assert result is not None and result.entries == () and result.snapshot_id == str(snapshot_id)


async def test_only_ready_active_snapshot_is_returned(db):
    snapshot_id = uuid4()
    scope = "group:1:2026-12-07:2026-12-07"
    snapshot = ScheduleSnapshot(id=snapshot_id, scope=scope, status="loading", started_at=datetime.now(UTC))
    db.add(snapshot)
    db.add(ActiveScheduleSnapshot(scope=scope, snapshot_id=snapshot_id))
    db.add(SnapshotScheduleEntry(snapshot_id=snapshot_id, source_id="123", lesson_date=date(2026, 12, 7)))
    db.commit()
    assert await read(db) is None
    snapshot.status = "ready"
    snapshot.completed_at = datetime.now(UTC)
    db.commit()
    result = await read(db)
    assert result is not None and [entry.source_id for entry in result.entries] == ["123"]


async def test_read_links_returns_only_selected_snapshot(db):
    first, second = uuid4(), uuid4()
    db.add_all(
        [
            ScheduleTeacher(source_id="10", last_name="Иванов", first_name="Иван"),
            ScheduleRoom(source_id="20", number="101"),
            ScheduleDiscipline(source_id="50", title="Математика"),
            ScheduleGroup(source_id="60", title="Группа"),
            SnapshotEntryAcademicGroup(snapshot_id=first, entry_id="1", group_id="60"),
            SnapshotEntryTeacher(snapshot_id=first, entry_id="1", teacher_id="10"),
            SnapshotEntryRoom(snapshot_id=first, entry_id="1", room_id="20"),
            SnapshotEntryStudyGroup(snapshot_id=first, entry_id="1", study_group_id="30"),
            SnapshotEntryDiscipline(snapshot_id=first, entry_id="1", discipline_id="50"),
            SnapshotEntryRoom(snapshot_id=second, entry_id="2", room_id="40"),
        ]
    )
    db.commit()
    links = await read_snapshot_links(SessionAdapter(db), first)
    assert {(link.entry_id, link.kind, link.source_id) for link in links} == {
        ("1", "teacher", "10"),
        ("1", "room", "20"),
        ("1", "study_group", "30"),
        ("1", "discipline", "50"),
        ("1", "academic_group", "60"),
    }
    assert {link.kind: link.name for link in links} == {
        "teacher": "Иванов Иван",
        "room": "101",
        "study_group": None,
        "discipline": "Математика",
        "academic_group": "Группа",
    }
