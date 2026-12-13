"""Тесты модуля snapshot_sync."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.schedule_cache import ScheduleCache
from app.models.outbox import OutboxEvent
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
from app.services.snapshot_sync import (
    IncompleteSnapshotError,
    _entry,
    _fetch_complete_range,
    _write_snapshot,
    sync_all_schedule_snapshot,
    sync_schedule_snapshot,
)
from app.source.tandem.schedule_reader import TandemScheduleReader


class _CacheSyncSession:
    """Асинхронный интерфейс с настоящими транзакциями тестовой SQLite."""

    def __init__(self, db):
        self.db = db

    @asynccontextmanager
    async def begin(self):
        with self.db.begin():
            yield

    def get_bind(self):
        return self.db.get_bind()

    def add(self, value):
        self.db.add(value)

    def add_all(self, values):
        self.db.add_all(values)

    async def run_sync(self, function, *args):
        return function(self.db, *args)

    async def execute(self, statement, values=None):
        return self.db.execute(statement, values)

    async def scalar(self, statement):
        return self.db.scalar(statement)

    async def get(self, model, key):
        return self.db.get(model, key)

    async def flush(self):
        self.db.flush()

    def in_transaction(self):
        return self.db.in_transaction()

    async def rollback(self):
        self.db.rollback()


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    for table in (
        ScheduleSnapshot.__table__,
        SnapshotScheduleEntry.__table__,
        SnapshotEntryTeacher.__table__,
        SnapshotEntryRoom.__table__,
        SnapshotEntryStudyGroup.__table__,
        SnapshotEntryDiscipline.__table__,
        SnapshotEntryAcademicGroup.__table__,
        ActiveScheduleSnapshot.__table__,
        OutboxEvent.__table__,
    ):
        table.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def row():
    return {
        "id": 123,
        "date_p": date(2026, 12, 7),
        "bellentrynumber_p": 1,
        "starttime_p": 525,
        "endtime_p": 605,
        "sysupdatedate_p": None,
        "activity_p": "Математика",
        "place_p": "101",
        "pps_p": "Преподаватель",
        "students_p": "Группа",
        "teacher_ids": [501],
        "room_ids": [601, 602],
        "study_group_ids": [701],
        "discipline_ids": [801],
        "academic_group_ids": [901],
        "week_alternation_codes": ["2"],
        "lesson_type_codes": ["alt.practice"],
    }


def test_publish_replaces_pointer_and_retains_previous_data(db):
    scope = "group:1:2026-12-07:2026-12-07"
    with db.begin():
        first = _write_snapshot(db, scope, [_entry(row(), datetime.now(UTC))])
    with db.begin():
        second = _write_snapshot(db, scope, [_entry(row(), datetime.now(UTC))])
    active = db.get(ActiveScheduleSnapshot, scope)
    assert str(active.snapshot_id) == second != first
    assert db.query(SnapshotScheduleEntry).count() == 2
    assert db.query(ScheduleSnapshot).filter_by(status="ready").count() == 2


def test_error_rolls_back_new_snapshot_and_preserves_active(db):
    scope = "group:1:2026-12-07:2026-12-07"
    with db.begin():
        first = _write_snapshot(db, scope, [_entry(row(), datetime.now(UTC))])
    with pytest.raises(IntegrityError), db.begin():
        _write_snapshot(db, scope, [_entry(row(), datetime.now(UTC)), _entry(row(), datetime.now(UTC))])
    assert str(db.get(ActiveScheduleSnapshot, scope).snapshot_id) == first
    assert db.query(ScheduleSnapshot).count() == 1


async def test_limit_never_publishes_incomplete_snapshot():
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = [row()] * 200
    session = AsyncMock()
    with pytest.raises(IncompleteSnapshotError):
        await sync_schedule_snapshot(reader, session, "group", 1, date(2026, 12, 7), date(2026, 12, 7))
    session.begin.assert_not_called()


@pytest.mark.parametrize("invalid_rows", [[row(), row()], [{**row(), "date_p": date(2026, 12, 8)}]])
async def test_invalid_data_never_starts_publication(invalid_rows):
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = invalid_rows
    session = AsyncMock()
    with pytest.raises(ValueError):
        await sync_schedule_snapshot(reader, session, "group", 1, date(2026, 12, 7), date(2026, 12, 7))
    session.begin.assert_not_called()


async def test_invalid_teacher_links_do_not_publish():
    reader, session = AsyncMock(), AsyncMock()
    reader.fetch.return_value = [{**row(), "teacher_ids": [1, 1]}]
    with pytest.raises(ValueError):
        await sync_schedule_snapshot(reader, session, "group", 1, date(2026, 12, 7), date(2026, 12, 7))
    session.begin.assert_not_called()


def test_null_text_fields_from_tandem_are_preserved():
    source = {**row(), "activity_p": None, "pps_p": None, "students_p": None}
    entry = _entry(source, datetime.now(UTC))
    assert (entry.activity, entry.teachers, entry.groups, entry.place) == (None, None, None, "101")


def test_event_without_bell_keeps_missing_pair():
    """Сохранить отсутствие номера пары у события без звонка."""
    source = {**row(), "bellentrynumber_p": None, "discipline_ids": []}
    assert _entry(source, datetime.now(UTC)).pair_number is None


async def test_sync_reads_source_and_publishes_in_one_transaction(db):
    class AsyncSessionAdapter:
        def get_bind(self):
            return db.get_bind()

        @asynccontextmanager
        async def begin(self):
            with db.begin():
                yield

        async def run_sync(self, function, *args):
            return function(db, *args)

        async def scalar(self, statement):
            return db.scalar(statement)

        def add_all(self, values):
            db.add_all(values)

    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = [row()]
    result = await sync_schedule_snapshot(
        reader, AsyncSessionAdapter(), "group", 1, date(2026, 12, 7), date(2026, 12, 7)
    )
    assert str(db.get(ActiveScheduleSnapshot, "group:1:2026-12-07:2026-12-07").snapshot_id) == result
    event = db.query(OutboxEvent).one()
    assert event.subject == result and event.event_type == "schedule.sync.completed"
    assert event.data["mode"] == "snapshot" and event.data["rows"] == 1
    assert isinstance(event.data["lag_seconds"], int) and event.data["lag_seconds"] >= 0
    assert db.query(SnapshotEntryTeacher).one().teacher_id == "501"
    assert {room.room_id for room in db.query(SnapshotEntryRoom).all()} == {"601", "602"}
    assert db.query(SnapshotEntryStudyGroup).one().study_group_id == "701"
    assert db.query(SnapshotEntryDiscipline).one().discipline_id == "801"
    assert db.query(SnapshotEntryAcademicGroup).one().group_id == "901"
    entry = db.query(SnapshotScheduleEntry).one()
    assert (entry.week_parity, entry.lesson_type) == ("odd", "practice")
    reader.fetch.assert_awaited_once_with("group", 1, date(2026, 12, 7), date(2026, 12, 7), limit=200)


async def test_complete_range_splits_only_when_source_limit_is_reached():
    """Считать обе части периода при достижении предела в источнике."""
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.side_effect = [[row()] * 200, [row()], [{**row(), "id": 124}]]
    rows = await _fetch_complete_range(reader, "group", 1, date(2026, 12, 7), date(2026, 12, 8))
    assert [item["id"] for item in rows] == [123, 124]
    assert reader.fetch.await_count == 3


async def test_all_schedule_pages_publish_only_after_last_page(db, monkeypatch):
    """Сохранить все страницы до публикации полного снимка."""

    class AsyncSessionAdapter:
        def get_bind(self):
            return db.get_bind()

        def add(self, value):
            db.add(value)

        def add_all(self, values):
            db.add_all(values)

        @asynccontextmanager
        async def begin(self):
            with db.begin():
                yield

        async def execute(self, statement, values):
            return db.execute(statement, values)

        async def get(self, model, key):
            return db.get(model, key)

        async def scalar(self, statement):
            return db.scalar(statement)

        async def flush(self):
            db.flush()

    monkeypatch.setattr("app.services.snapshot_sync._LIMIT", 2)
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch_all_consistent_page.side_effect = [
        ([row(), {**row(), "id": 124}], "1:2:"),
        ([{**row(), "id": 125}], "1:2:"),
    ]
    result = await sync_all_schedule_snapshot(
        reader, AsyncSessionAdapter(), date(2026, 12, 7), date(2026, 12, 7)
    )
    active = db.get(ActiveScheduleSnapshot, "all:2026-12-07:2026-12-07")
    assert str(active.snapshot_id) == result
    event = db.query(OutboxEvent).one()
    assert event.event_type == "schedule.sync.completed"
    assert event.data["mode"] == "snapshot" and event.data["rows"] == 3
    assert isinstance(event.data["lag_seconds"], int) and event.data["lag_seconds"] >= 0
    assert db.query(SnapshotScheduleEntry).count() == 3
    assert db.query(SnapshotEntryAcademicGroup).count() == 3
    assert reader.fetch_all_consistent_page.await_args_list[1].kwargs["after_id"] == 124


async def test_all_schedule_failure_keeps_previous_snapshot(db, monkeypatch):
    """Не подменять предыдущий снимок при ошибке на следующей странице."""

    class AsyncSessionAdapter:
        def add(self, value):
            db.add(value)

        def add_all(self, values):
            db.add_all(values)

        @asynccontextmanager
        async def begin(self):
            with db.begin():
                yield

        async def execute(self, statement, values):
            return db.execute(statement, values)

        async def get(self, model, key):
            return db.get(model, key)

        async def scalar(self, statement):
            return db.scalar(statement)

    scope = "all:2026-12-07:2026-12-07"
    with db.begin():
        previous_id = _write_snapshot(db, scope, [_entry(row(), datetime.now(UTC))])
    monkeypatch.setattr("app.services.snapshot_sync._LIMIT", 2)
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch_all_consistent_page.side_effect = [
        ([row(), {**row(), "id": 124}], "1:2:"),
        RuntimeError("source unavailable"),
    ]
    with pytest.raises(RuntimeError, match="source unavailable"):
        await sync_all_schedule_snapshot(reader, AsyncSessionAdapter(), date(2026, 12, 7), date(2026, 12, 7))
    assert str(db.get(ActiveScheduleSnapshot, scope).snapshot_id) == previous_id
    assert db.query(ScheduleSnapshot).filter_by(status="failed").count() == 1
    db.rollback()
    reader.fetch_all_consistent_page.side_effect = [
        ([row(), {**row(), "id": 124}], "1:2:"),
        ([{**row(), "id": 125}], "1:3:"),
    ]
    with pytest.raises(ValueError, match="Источник изменился"):
        await sync_all_schedule_snapshot(reader, AsyncSessionAdapter(), date(2026, 12, 7), date(2026, 12, 7))
    assert str(db.get(ActiveScheduleSnapshot, scope).snapshot_id) == previous_id


async def test_cancelled_all_schedule_sync_marks_snapshot_failed_and_reraises(db, monkeypatch):
    """Переводить отменённый снимок в failed и пробрасывать CancelledError."""

    class AsyncSessionAdapter:
        def get_bind(self):
            return db.get_bind()

        def add(self, value):
            db.add(value)

        def add_all(self, values):
            db.add_all(values)

        @asynccontextmanager
        async def begin(self):
            with db.begin():
                yield

        async def execute(self, statement, values=None):
            return db.execute(statement) if values is None else db.execute(statement, values)

        async def get(self, model, key):
            return db.get(model, key)

        def in_transaction(self):
            return db.in_transaction()

        async def rollback(self):
            db.rollback()

    monkeypatch.setattr("app.services.snapshot_sync._LIMIT", 2)
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch_all_consistent_page.side_effect = [
        ([row(), {**row(), "id": 124}], "1:2:"),
        asyncio.CancelledError(),
    ]
    with pytest.raises(asyncio.CancelledError):
        await sync_all_schedule_snapshot(reader, AsyncSessionAdapter(), date(2026, 12, 7), date(2026, 12, 7))
    assert db.query(ScheduleSnapshot).filter_by(status="failed").count() == 1
    assert db.query(ScheduleSnapshot).filter_by(status="loading").count() == 0
    assert db.get(ActiveScheduleSnapshot, "all:2026-12-07:2026-12-07") is None


@pytest.mark.parametrize("kind", ["group", "all"])
async def test_cache_is_invalidated_only_after_committed_publication(db, kind):
    """Вызвать сброс после commit и только для опубликованной активной версии."""
    day = date(2026, 12, 7)
    scope = f"group:1:{day}:{day}" if kind == "group" else f"all:{day}:{day}"
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = [row()]
    reader.fetch_all_consistent_page.return_value = ([row()], "1:2:")
    cache = AsyncMock(spec=ScheduleCache)

    async def committed_invalidation():
        assert not db.in_transaction()
        with Session(db.get_bind()) as observer:
            active = observer.get(ActiveScheduleSnapshot, scope)
            assert active is not None
            assert observer.get(ScheduleSnapshot, active.snapshot_id).status == "ready"
        return True

    cache.invalidate_all.side_effect = committed_invalidation
    if kind == "group":
        await sync_schedule_snapshot(reader, _CacheSyncSession(db), "group", 1, day, day, cache=cache)
    else:
        await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, cache=cache)
    cache.invalidate_all.assert_awaited_once()


@pytest.mark.parametrize("kind", ["group", "all"])
async def test_failed_publication_keeps_cache(db, kind):
    """Не очищать полезный кэш после ошибки чтения источника."""
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.side_effect = ConnectionError("Источник недоступен")
    reader.fetch_all_consistent_page.side_effect = ConnectionError("Источник недоступен")
    cache = AsyncMock(spec=ScheduleCache)
    day = date(2026, 12, 7)
    with pytest.raises(ConnectionError):
        if kind == "group":
            await sync_schedule_snapshot(reader, _CacheSyncSession(db), "group", 1, day, day, cache=cache)
        else:
            await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, cache=cache)
    cache.invalidate_all.assert_not_awaited()


@pytest.mark.parametrize("kind", ["group", "all"])
async def test_rolled_back_commit_keeps_cache(db, kind):
    """Не сбрасывать кэш, если публикация откатилась при фиксации транзакции."""
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = [row()]
    reader.fetch_all_consistent_page.return_value = ([row()], "1:2:")
    cache = AsyncMock(spec=ScheduleCache)
    day = date(2026, 12, 7)

    def fail_ready_commit(session):
        if session.scalar(select(ScheduleSnapshot.id).where(ScheduleSnapshot.status == "ready")):
            raise RuntimeError("Ошибка фиксации")

    event.listen(db, "before_commit", fail_ready_commit)
    try:
        with pytest.raises(RuntimeError, match="Ошибка фиксации"):
            if kind == "group":
                await sync_schedule_snapshot(reader, _CacheSyncSession(db), "group", 1, day, day, cache=cache)
            else:
                await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, cache=cache)
    finally:
        event.remove(db, "before_commit", fail_ready_commit)
    cache.invalidate_all.assert_not_awaited()
    assert db.query(ActiveScheduleSnapshot).count() == 0


@pytest.mark.parametrize("kind", ["group", "all"])
async def test_rejected_older_snapshot_does_not_invalidate_cache(db, kind):
    """Не сбрасывать кэш, если конкурирующая более новая версия уже опубликована."""
    day = date(2026, 12, 7)
    scope = f"group:1:{day}:{day}" if kind == "group" else f"all:{day}:{day}"
    with db.begin():
        previous = _write_snapshot(
            db,
            scope,
            [_entry(row(), datetime.now(UTC))],
            started_at=datetime.now(UTC) + timedelta(days=1),
        )
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = [row()]
    reader.fetch_all_consistent_page.return_value = ([row()], "1:2:")
    cache = AsyncMock(spec=ScheduleCache)
    if kind == "group":
        await sync_schedule_snapshot(reader, _CacheSyncSession(db), "group", 1, day, day, cache=cache)
    else:
        await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, cache=cache)
    cache.invalidate_all.assert_not_awaited()
    assert str(db.get(ActiveScheduleSnapshot, scope).snapshot_id) == previous


@pytest.mark.parametrize("kind", ["group", "all"])
async def test_invalidation_failure_does_not_revert_publication(db, kind):
    """Сохранить готовый снимок при ожидаемом отказе Redis после commit."""
    day = date(2026, 12, 7)
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch.return_value = []
    reader.fetch_all_consistent_page.return_value = ([], "1:2:")
    cache = AsyncMock(spec=ScheduleCache)
    cache.invalidate_all.return_value = False
    if kind == "group":
        result = await sync_schedule_snapshot(
            reader, _CacheSyncSession(db), "group", 1, day, day, cache=cache
        )
    else:
        result = await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, cache=cache)
    assert db.query(ScheduleSnapshot).filter_by(status="ready").count() == 1
    assert str(db.query(ActiveScheduleSnapshot).one().snapshot_id) == result
    cache.invalidate_all.assert_awaited_once()


def test_older_started_write_snapshot_does_not_overwrite_newer_active(db):
    """Не позволять более старому _write_snapshot перезаписать активный снимок нового запуска."""
    scope = "group:1:2026-12-07:2026-12-07"
    t1 = datetime.now(UTC)
    t2 = t1 + timedelta(seconds=5)
    with db.begin():
        newer_id = _write_snapshot(db, scope, [_entry(row(), t2)], started_at=t2)
    with db.begin():
        older_id = _write_snapshot(db, scope, [_entry(row(), t1)], started_at=t1)
    assert older_id != newer_id
    assert str(db.get(ActiveScheduleSnapshot, scope).snapshot_id) == newer_id


async def test_older_all_schedule_sync_does_not_overwrite_newer_active_snapshot(db, monkeypatch):
    """Не позволять более раннему sync_all_schedule_snapshot откатить указатель после более нового."""

    class AsyncSessionAdapter:
        def get_bind(self):
            return db.get_bind()

        def add(self, value):
            db.add(value)

        def add_all(self, values):
            db.add_all(values)

        @asynccontextmanager
        async def begin(self):
            with db.begin():
                yield

        async def execute(self, statement, values=None):
            return db.execute(statement) if values is None else db.execute(statement, values)

        async def get(self, model, key):
            return db.get(model, key)

        async def flush(self):
            db.flush()

        async def scalar(self, statement):
            return db.scalar(statement)

    day = date(2026, 12, 7)
    scope = f"all:{day.isoformat()}:{day.isoformat()}"
    monkeypatch.setattr("app.services.snapshot_sync._LIMIT", 2)

    older_started = asyncio.Event()
    release_older = asyncio.Event()

    async def older_fetch_all(*_args, **_kwargs):
        older_started.set()
        await release_older.wait()
        return [row()], "1:2:"

    older_reader = AsyncMock(spec=TandemScheduleReader)
    older_reader.fetch_all_consistent_page.side_effect = older_fetch_all
    newer_reader = AsyncMock(spec=TandemScheduleReader)
    newer_reader.fetch_all_consistent_page.return_value = ([{**row(), "id": 124}], "1:2:")

    older_task = asyncio.create_task(
        sync_all_schedule_snapshot(older_reader, AsyncSessionAdapter(), day, day)
    )
    await older_started.wait()
    await asyncio.sleep(0.01)
    newer_id = await sync_all_schedule_snapshot(newer_reader, AsyncSessionAdapter(), day, day)
    release_older.set()
    older_id = await older_task

    assert older_id != newer_id
    assert str(db.get(ActiveScheduleSnapshot, scope).snapshot_id) == newer_id
    events = db.query(OutboxEvent).all()
    assert len(events) == 1
    assert events[0].subject == newer_id


@pytest.mark.parametrize("fails", [False, True])
async def test_sync_status_success_requires_committed_publication(db, fails):
    reader = AsyncMock(spec=TandemScheduleReader)
    reader.fetch_all_consistent_page.return_value = ([], "1:2:")
    status = AsyncMock()
    day = date(2026, 12, 7)

    async def committed_success(at, *, data_as_of):
        assert not db.in_transaction()
        assert at == data_as_of
        with Session(db.get_bind()) as observer:
            active = observer.get(ActiveScheduleSnapshot, f"all:{day}:{day}")
            assert active is not None
            assert observer.get(ScheduleSnapshot, active.snapshot_id).completed_at is not None

    status.record_success.side_effect = committed_success
    if fails:
        reader.fetch_all_consistent_page.side_effect = ConnectionError("Источник недоступен")
        with pytest.raises(ConnectionError):
            await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, status_store=status)
        status.record_success.assert_not_awaited()
    else:
        await sync_all_schedule_snapshot(reader, _CacheSyncSession(db), day, day, status_store=status)
        status.record_success.assert_awaited_once()
