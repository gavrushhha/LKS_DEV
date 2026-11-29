"""Тесты модуля snapshot_read."""

from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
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
from app.services.snapshot_read import (
    read_all_schedule_snapshot,
    read_schedule_snapshot,
    read_snapshot_links,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )

    @event.listens_for(engine, "connect")
    def register_functions(dbapi_connection, _record):
        dbapi_connection.create_function(
            "concat_ws", -1, lambda sep, *args: sep.join(str(a) for a in args if a is not None)
        )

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


async def test_teacher_name_skips_missing_or_blank_parts_without_double_spaces(db):
    """Пропускать пустые части ФИО преподавателя без двойных пробелов."""
    snapshot_id = uuid4()
    db.add_all(
        [
            ScheduleTeacher(source_id="10", last_name="Иванов", first_name=None, middle_name="Иванович"),
            ScheduleTeacher(source_id="11", last_name="  ", first_name="", middle_name=None),
            SnapshotEntryTeacher(snapshot_id=snapshot_id, entry_id="1", teacher_id="10"),
            SnapshotEntryTeacher(snapshot_id=snapshot_id, entry_id="2", teacher_id="11"),
        ]
    )
    db.commit()
    links = await read_snapshot_links(SessionAdapter(db), snapshot_id)
    assert {link.source_id: link.name for link in links} == {
        "10": "Иванов Иванович",
        "11": None,
    }


async def test_empty_dictionary_strings_fall_back_or_become_none(db):
    """Трактовать пустые строки в справочниках как отсутствующие значения."""
    snapshot_id = uuid4()
    db.add_all(
        [
            ScheduleRoom(source_id="20", title="", number="101"),
            ScheduleRoom(source_id="21", title="", number=""),
            ScheduleGroup(source_id="60", title="", short_title="ИТ-1"),
            ScheduleGroup(source_id="61", title="", short_title=""),
            ScheduleDiscipline(source_id="50", title=""),
            SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id="1", room_id="20"),
            SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id="2", room_id="21"),
            SnapshotEntryAcademicGroup(snapshot_id=snapshot_id, entry_id="1", group_id="60"),
            SnapshotEntryAcademicGroup(snapshot_id=snapshot_id, entry_id="2", group_id="61"),
            SnapshotEntryDiscipline(snapshot_id=snapshot_id, entry_id="1", discipline_id="50"),
        ]
    )
    db.commit()
    links = await read_snapshot_links(SessionAdapter(db), snapshot_id)
    by_key = {(link.kind, link.source_id): link.name for link in links}
    assert by_key == {
        ("room", "20"): "101",
        ("room", "21"): None,
        ("academic_group", "60"): "ИТ-1",
        ("academic_group", "61"): None,
        ("discipline", "50"): None,
    }


async def test_snapshot_pagination_and_entry_id_filtered_links(db):
    """Читать снимок страницами по курсору и загружать связи только для выбранных занятий."""
    snapshot_id = uuid4()
    day1, day2 = date(2026, 12, 7), date(2026, 12, 8)
    all_scope = f"all:{day1.isoformat()}:{day2.isoformat()}"
    group_scope = f"group:1:{day1.isoformat()}:{day2.isoformat()}"
    db.add_all(
        [
            ScheduleSnapshot(
                id=snapshot_id,
                scope=group_scope,
                status="ready",
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
            ),
            ActiveScheduleSnapshot(scope=group_scope, snapshot_id=snapshot_id),
            SnapshotScheduleEntry(snapshot_id=snapshot_id, source_id="1", lesson_date=day1),
            SnapshotScheduleEntry(snapshot_id=snapshot_id, source_id="2", lesson_date=day1),
            SnapshotScheduleEntry(snapshot_id=snapshot_id, source_id="3", lesson_date=day2),
            SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id="1", room_id="101"),
            SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id="2", room_id="102"),
            SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id="3", room_id="103"),
        ]
    )
    all_snapshot_id = uuid4()
    db.add_all(
        [
            ScheduleSnapshot(
                id=all_snapshot_id,
                scope=all_scope,
                status="ready",
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
            ),
            ActiveScheduleSnapshot(scope=all_scope, snapshot_id=all_snapshot_id),
            SnapshotScheduleEntry(snapshot_id=all_snapshot_id, source_id="10", lesson_date=day1),
            SnapshotScheduleEntry(snapshot_id=all_snapshot_id, source_id="20", lesson_date=day2),
        ]
    )
    db.commit()

    adapter = SessionAdapter(db)
    page1 = await read_schedule_snapshot(adapter, "group", 1, day1, day2, limit=2)
    assert page1 is not None
    assert [entry.source_id for entry in page1.entries] == ["1", "2"]
    assert page1.next_cursor == (day1, "2")

    page2 = await read_schedule_snapshot(
        adapter,
        "group",
        1,
        day1,
        day2,
        after_date=page1.next_cursor[0],
        after_id=page1.next_cursor[1],
        expected_snapshot_id=page1.snapshot_id,
        limit=2,
    )
    assert page2 is not None
    assert [entry.source_id for entry in page2.entries] == ["3"]
    assert page2.next_cursor is None

    replacement = ScheduleSnapshot(
        id=uuid4(),
        scope=group_scope,
        status="ready",
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
    )
    db.add(replacement)
    db.flush()
    db.get(ActiveScheduleSnapshot, group_scope).snapshot_id = replacement.id
    db.commit()
    with pytest.raises(ValueError, match="Снимок изменился"):
        await read_schedule_snapshot(
            adapter,
            "group",
            1,
            day1,
            day2,
            after_date=page1.next_cursor[0],
            after_id=page1.next_cursor[1],
            expected_snapshot_id=page1.snapshot_id,
        )

    all_page1 = await read_all_schedule_snapshot(adapter, day1, day2, limit=1)
    assert all_page1 is not None
    assert [entry.source_id for entry in all_page1.entries] == ["10"]
    assert all_page1.next_cursor == (day1, "10")

    links_page1 = await read_snapshot_links(
        adapter, snapshot_id, entry_ids=[entry.source_id for entry in page1.entries]
    )
    assert {(link.entry_id, link.source_id) for link in links_page1} == {("1", "101"), ("2", "102")}
    assert await read_snapshot_links(adapter, snapshot_id, entry_ids=()) == ()


async def test_snapshot_pagination_validation(db):
    """Отклонять некорректные параметры курсора и размера страницы."""
    adapter = SessionAdapter(db)
    day = date(2026, 12, 7)
    for kwargs in (
        {"limit": 0},
        {"limit": 201},
        {"after_date": day, "after_id": ""},
        {"after_id": "1"},
    ):
        with pytest.raises(ValueError):
            await read_schedule_snapshot(adapter, "group", 1, day, day, **kwargs)
