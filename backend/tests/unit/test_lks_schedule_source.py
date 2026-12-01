"""Проверки адаптера Т2 на настоящих SQL-выборках из тестовой БД."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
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
from app.repositories.schedule_repository import ScheduleRepository
from app.services.bell_schedule_service import LksBellScheduleSource
from app.services.lks_schedule_source import LksScheduleSource

START, END = date(2026, 11, 30), date(2026, 12, 2)
SCOPE = "all:2026-11-01:2026-12-31"


def seed(db, scope=SCOPE, started_at=None):
    """Создать готовую версию расписания в структуре таблиц Т2."""
    snapshot_id = uuid4()
    db.add(
        ScheduleSnapshot(
            id=snapshot_id,
            scope=scope,
            status="ready",
            started_at=started_at or datetime(2026, 11, 29, tzinfo=UTC),
            completed_at=datetime(2026, 11, 29, 10, tzinfo=UTC),
        )
    )
    db.flush()
    for entry_id, day, group, teacher, room, lesson in (
        ("1", START, "10", "20", "30", "lecture"),
        ("2", date(2026, 12, 1), "10", "21", "31", "practice"),
        ("3", END, "10", "20", "30", "lecture"),
        ("4", START, "11", "21", "31", "practice"),
        ("5", date(2026, 12, 7), "10", "20", "30", "lecture"),
    ):
        db.add(
            SnapshotScheduleEntry(
                snapshot_id=snapshot_id,
                source_id=entry_id,
                lesson_date=day,
                pair_number=1,
                week_parity="odd",
                lesson_type=lesson,
                start_minutes=540,
                end_minutes=630,
            )
        )
        db.flush()
        db.add_all(
            [
                SnapshotEntryAcademicGroup(snapshot_id=snapshot_id, entry_id=entry_id, group_id=group),
                SnapshotEntryTeacher(snapshot_id=snapshot_id, entry_id=entry_id, teacher_id=teacher),
                SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id=entry_id, room_id=room),
                SnapshotEntryDiscipline(snapshot_id=snapshot_id, entry_id=entry_id, discipline_id="40"),
            ]
        )
    active = db.get(ActiveScheduleSnapshot, scope)
    if active is None:
        db.add(ActiveScheduleSnapshot(scope=scope, snapshot_id=snapshot_id))
    else:
        active.snapshot_id = snapshot_id
    db.commit()
    return snapshot_id


@pytest.fixture
def local_source():
    """Создать локальную БД с таблицами Т2 и адаптер асинхронной сессии."""
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )

    @event.listens_for(engine, "connect")
    def register_functions(connection, _record):
        connection.create_function(
            "concat_ws", -1, lambda sep, *values: sep.join(str(v) for v in values if v is not None)
        )

    for model in (
        ScheduleSnapshot,
        SnapshotScheduleEntry,
        ActiveScheduleSnapshot,
        SnapshotEntryAcademicGroup,
        SnapshotEntryTeacher,
        SnapshotEntryRoom,
        SnapshotEntryDiscipline,
        SnapshotEntryStudyGroup,
        ScheduleGroup,
        ScheduleTeacher,
        ScheduleRoom,
        ScheduleDiscipline,
    ):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add_all(
            [
                ScheduleGroup(source_id="10", title="ИОП-ИТ-24/1"),
                ScheduleGroup(source_id="11", title="ИОП-ИТ-24/2"),
                ScheduleTeacher(source_id="20", last_name="Иванов", first_name="Иван"),
                ScheduleTeacher(source_id="21", last_name="Петрова"),
                ScheduleRoom(source_id="30", number="101"),
                ScheduleRoom(source_id="31", title="Лаборатория"),
                ScheduleDiscipline(source_id="40", title="Математика"),
            ]
        )
        seed(db)

        class SessionAdapter:
            async def scalars(self, statement):
                return db.scalars(statement)

            async def execute(self, statement):
                return db.execute(statement)

        @asynccontextmanager
        async def sessions():
            yield SessionAdapter()

        yield db, LksScheduleSource(ScheduleRepository(sessions))
    engine.dispose()


async def fetch(source, **changes):
    """Прочитать обычную выборку группы с дополнительными параметрами."""
    return await source.fetch(**({"date_from": START, "date_to": END, "group_id": "10"} | changes))


async def test_bells_from_published_rows(local_source):
    """Собрать время из тех же строк Т2 и убрать повторы занятий."""
    _, source = local_source
    result = await LksBellScheduleSource(source._repository).fetch_bells()
    assert result.data_as_of is not None
    assert [p.model_dump() for p in result.schedules[0].pairs] == [
        {"number": 1, "starts_at": "09:00", "ends_at": "10:30"}
    ]


async def test_bells_keep_time_variants(local_source):
    """Не терять подтверждённый вариант времени одинакового номера пары."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).filter_by(source_id="2").update(
        {"start_minutes": 600, "end_minutes": 690}
    )
    db.commit()
    pairs = (await LksBellScheduleSource(source._repository).fetch_bells()).schedules[0].pairs
    assert len(pairs) == 2 and {p.starts_at for p in pairs} == {"09:00", "10:00"}


async def test_bells_ignore_superseded_period(local_source):
    """Не возвращать уникальное старое время из перекрытой новой публикацией даты."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).filter_by(source_id="1").update({"pair_number": 10})
    db.commit()
    seed(db, scope="all:2026-11-30:2026-11-30", started_at=datetime(2026, 11, 30, tzinfo=UTC))
    pairs = (await LksBellScheduleSource(source._repository).fetch_bells()).schedules[0].pairs
    assert all(p.number != 10 for p in pairs)


async def test_bells_ignore_freshness_of_fully_superseded_snapshots(local_source):
    """Вычислить актуальность по снимкам, которые ещё определяют результат."""
    db, source = local_source
    newer = seed(db, scope="all:2026-10-01:2027-01-01", started_at=datetime(2026, 11, 30, tzinfo=UTC))
    confirmed = datetime(2026, 11, 30, 2)
    db.query(ScheduleSnapshot).filter_by(id=newer).update({"completed_at": confirmed})
    db.commit()

    catalog = await LksBellScheduleSource(source._repository).fetch_bells()
    assert catalog.data_as_of == confirmed


async def test_bells_empty_and_missing_publication(local_source):
    """Различить пустой опубликованный снимок и отсутствие публикации."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).delete()
    db.commit()
    reader = LksBellScheduleSource(source._repository)
    assert (await reader.fetch_bells()).schedules == []
    db.query(ActiveScheduleSnapshot).delete()
    db.commit()
    with pytest.raises(ApiError) as error:
        await reader.fetch_bells()
    assert error.value.code == "schedule_snapshot_missing"


@pytest.mark.parametrize("field,value", [("start_minutes", None), ("end_minutes", 500), ("pair_number", 11)])
async def test_bells_skip_incomplete_time(local_source, field, value):
    """Пропустить некорректный интервал с предупреждением, сохранив остальные валидные пары."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).filter_by(source_id="1").update({field: value})
    db.commit()
    result = await LksBellScheduleSource(source._repository).fetch_bells()
    assert [p.model_dump() for p in result.schedules[0].pairs] == [
        {"number": 1, "starts_at": "09:00", "ends_at": "10:30"}
    ]


async def test_entry_combined_teacher_and_curator_keeps_other_teacher(local_source):
    """Для преподавателя-куратора на занятии его группы с другим преподавателем не занулять teacher."""
    _, source = local_source
    # Занятие 2: группа 10, преподаватель 21. Пользователь: куратор группы 10 + преподаватель 20.
    user = User("u", "u", ("teacher", "curator"), schedule_group_ids=("10",), schedule_teacher_id="20")
    card = await source.fetch_entry("2", user=user)
    assert len(card.items) == 1
    assert card.items[0].group is not None and card.items[0].group.id == "10"
    assert card.items[0].teacher is not None and card.items[0].teacher.id == "21"


@pytest.mark.parametrize("offset, expected", [(None, None), (180, "2026-11-28T09:00:00+03:00")])
async def test_entry_matches_collection_and_preserves_source_timestamp(
    local_source, monkeypatch, offset, expected
):
    """Вернуть одну карточку без преобразования ID, используя тот же маппинг, что и список."""
    db, source = local_source
    monkeypatch.setattr(settings, "tandem_source_utc_offset_minutes", offset)
    updated = datetime(2026, 11, 28, 9)
    db.query(SnapshotScheduleEntry).filter_by(source_id="1").update({"source_updated_at": updated})
    db.commit()
    card = await source.fetch_entry("1")
    listed = (await fetch(source)).items[0]
    assert card.meta.limit == 1 and card.meta.next_cursor is None
    assert card.items[0].model_dump(exclude={"source"}) == listed.model_dump(exclude={"source"})
    card_time = card.items[0].source.updated_at
    list_time = listed.source.updated_at
    assert (card_time.isoformat() if card_time else None) == expected
    assert card_time == list_time
    assert card.items[0].source.fetched_at is not None
    assert card.data_as_of is not None


def test_previous_cache_timestamp_is_normalized(monkeypatch):
    """Не отдавать дату без смещения из сохранённых до обновления ответов."""
    from app.schemas.schedule import SourceInfo

    data = '{"updated_at": "2026-11-28T09:00:00"}'
    monkeypatch.setattr(settings, "tandem_source_utc_offset_minutes", None)
    assert SourceInfo.model_validate_json(data).updated_at is None
    monkeypatch.setattr(settings, "tandem_source_utc_offset_minutes", 180)
    stamp = SourceInfo.model_validate_json(data).updated_at
    assert stamp is not None and stamp.isoformat() == "2026-11-28T09:00:00+03:00"


@pytest.mark.parametrize("entry_id", ["unknown", "01", "1' OR '1'='1"])
async def test_entry_lookup_is_exact_and_parameterized(local_source, entry_id):
    """Не преобразовывать строковый ID в число и не выполнять его как SQL."""
    _, source = local_source
    assert (await source.fetch_entry(entry_id)).items == []


async def test_entry_needs_published_snapshot(local_source):
    """Различить отсутствие готовых публикаций и отсутствие ID в готовой публикации."""
    db, source = local_source
    db.query(ActiveScheduleSnapshot).delete()
    db.commit()
    with pytest.raises(ApiError) as error:
        await source.fetch_entry("1")
    assert error.value.code == "schedule_snapshot_missing"


async def test_entry_ignores_unpublished_version(local_source):
    """Не читать более новую, но ещё не опубликованную версию занятия."""
    db, source = local_source
    original = db.get(ActiveScheduleSnapshot, SCOPE).snapshot_id
    seed(db, started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.get(ActiveScheduleSnapshot, SCOPE).snapshot_id = original
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=original, source_id="1").update({"pair_number": 3})
    db.commit()
    assert (await source.fetch_entry("1")).items[0].pair_number == 3


@pytest.mark.parametrize("scope", ["all:2026-11-30:2026-11-30", "group:10:2026-11-30:2026-11-30"])
async def test_entry_removed_from_newer_overlapping_scope(local_source, scope):
    """Не воскрешать занятие из старой активной области после подтверждённого удаления."""
    db, source = local_source
    newer = seed(db, scope=scope, started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=newer, source_id="1").delete()
    db.commit()
    assert (await source.fetch_entry("1")).items == []


async def test_entry_uses_latest_snapshot_and_matching_links(local_source):
    """Взять поля и связи одной новой публикации, не смешав их со старой."""
    db, source = local_source
    newer = seed(db, scope="all:2026-11-30:2026-11-30", started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=newer, source_id="1").update({"pair_number": 2})
    db.query(SnapshotEntryTeacher).filter_by(snapshot_id=newer, entry_id="1").update({"teacher_id": "21"})
    db.commit()
    item = (await source.fetch_entry("1")).items[0]
    assert item.pair_number == 2 and item.teacher.id == "21"


async def test_entry_not_hidden_by_unrelated_newer_scope(local_source):
    """Не считать удалением пустую выборку другой группы или другого дня."""
    db, source = local_source
    newer = seed(db, scope="group:11:2026-11-30:2026-11-30", started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=newer, source_id="1").delete()
    db.commit()
    assert (await source.fetch_entry("1")).items[0].id == "1"
    assert (await source.fetch_entry("2")).items[0].id == "2"


@pytest.mark.parametrize("field,value", [("pair_number", None), ("week_parity", "unknown")])
async def test_incomplete_entry_returns_domain_error(local_source, field, value):
    """Не превращать неполные поля источника в выдуманные значения карточки."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).filter_by(source_id="1").update({field: value})
    db.commit()
    with pytest.raises(ApiError) as error:
        await source.fetch_entry("1")
    assert error.value.status_code == 503 and error.value.code == "schedule_data_incomplete"


async def test_entry_database_failure_is_503():
    """Преобразовать ошибку БД карточки в ожидаемый ответ недоступного источника."""
    repository = AsyncMock(spec=ScheduleRepository)
    repository.read_entry.side_effect = SQLAlchemyError("test connection failure")
    with pytest.raises(ApiError) as error:
        await LksScheduleSource(repository).fetch_entry("1")
    assert error.value.code == "schedule_source_unavailable"


async def test_maps_real_t2_ids_names_and_times(local_source):
    """Преобразовать строки и справочники Т2 без тестовых UUID."""
    _, source = local_source
    result = await fetch(source)
    assert [entry.id for entry in result.items] == ["1", "2", "3"]
    first = result.items[0]
    assert first.group.id == "10" and first.group.name == "ИОП-ИТ-24/1"
    assert first.teacher.name == "Иванов Иван"
    assert first.room.name == "101"
    assert first.discipline.name == "Математика"
    assert (first.starts_at, first.ends_at) == ("09:00", "10:30")
    assert first.source.system == "tandem" and first.source.fetched_at is not None


async def test_room_exists_in_published_dictionary(local_source):
    """Проверить существующую и отсутствующую аудитории по локальному справочнику."""
    _, source = local_source
    assert await source.room_exists("30") is True
    assert await source.room_exists("9999") is False


async def test_combined_filters_apply_before_pagination(local_source):
    """Отфильтровать период и все признаки до применения LIMIT."""
    _, source = local_source
    options = {"teacher_id": "20", "room_id": "30", "lesson_type": "lecture", "limit": 1}
    first = await fetch(source, **options)
    second = await fetch(source, **options, cursor=first.meta.next_cursor)
    assert [e.id for e in first.items] == ["1"]
    assert [e.id for e in second.items] == ["3"]
    assert second.meta.next_cursor is None


async def test_empty_selection_is_distinct_from_missing_snapshot(local_source):
    """Вернуть пустой успех лишь при наличии готового покрывающего снимка."""
    db, source = local_source
    assert (await fetch(source, group_id="99")).items == []
    db.query(ActiveScheduleSnapshot).delete()
    db.commit()
    with pytest.raises(ApiError) as error:
        await fetch(source)
    assert error.value.status_code == 503
    assert error.value.code == "schedule_snapshot_missing"


async def test_snapshot_must_cover_whole_period(local_source):
    """Не выдавать частичный период как полное расписание."""
    _, source = local_source
    with pytest.raises(ApiError) as error:
        await fetch(source, date_to=date(2027, 1, 1))
    assert error.value.code == "schedule_snapshot_missing"


async def test_cursor_is_bound_to_filters_and_snapshot(local_source):
    """Отклонить чужой курсор и продолжение после смены активной версии."""
    db, source = local_source
    first = await fetch(source, limit=1)
    with pytest.raises(ValueError, match="Курсор"):
        await fetch(source, group_id="11", cursor=first.meta.next_cursor)
    seed(db, started_at=datetime(2026, 11, 29, 12, tzinfo=UTC))
    with pytest.raises(ApiError) as error:
        await fetch(source, cursor=first.meta.next_cursor)
    assert error.value.status_code == 409


async def test_student_requires_personal_snapshot(local_source):
    """Не подменять личную выборку студента общим расписанием."""
    db, source = local_source
    with pytest.raises(ApiError) as error:
        await fetch(source, group_id=None, student_id="77")
    assert error.value.code == "schedule_snapshot_missing"
    seed(db, scope="student:77:2026-11-01:2026-12-31")
    assert (await fetch(source, student_id="77")).items


@pytest.mark.parametrize("value", ["bad", "001", "0", "-1", "9167180b-d48f-4a43-8c7d-34f1ff25c7ee"])
async def test_real_ids_are_validated(local_source, value):
    """Не использовать UUID заглушки или некорректный ID в Т2."""
    _, source = local_source
    with pytest.raises(ValueError, match="ID"):
        await fetch(source, group_id=value)


@pytest.mark.parametrize("field", ["pair_number", "week_parity"])
async def test_unknown_required_field_is_not_invented(local_source, field):
    """Сообщить о неполных данных вместо выдуманной пары или периодичности."""
    db, source = local_source
    row = db.query(SnapshotScheduleEntry).filter_by(source_id="1").one()
    setattr(row, field, None)
    db.commit()
    with pytest.raises(ApiError) as error:
        await fetch(source)
    assert error.value.code == "schedule_data_incomplete"


async def test_multiple_references_require_unambiguous_projection(local_source):
    """Детерминированно агрегировать нескольких преподавателей и группы без ложного 503."""
    db, source = local_source
    snapshot_id = db.query(ActiveScheduleSnapshot).one().snapshot_id
    db.add(SnapshotEntryTeacher(snapshot_id=snapshot_id, entry_id="1", teacher_id="21"))
    db.add(SnapshotEntryAcademicGroup(snapshot_id=snapshot_id, entry_id="1", group_id="11"))
    db.commit()
    by_teacher = await fetch(source, group_id=None, teacher_id="20")
    assert by_teacher.items[0].teacher.id == "20"
    assert by_teacher.items[0].group.id == "10"
    assert by_teacher.items[0].group.name == "ИОП-ИТ-24/1, ИОП-ИТ-24/2"
    by_group = await fetch(source, group_id="10")
    assert by_group.items[0].group.id == "10"
    assert by_group.items[0].group.name == "ИОП-ИТ-24/1"
    assert by_group.items[0].teacher.id == "20"
    assert by_group.items[0].teacher.name == "Иванов Иван, Петрова"


async def test_cross_chunk_all_snapshots_and_pair_ordering(local_source):
    """Склеить соседние 92-дневные снимки all:* на стыке периодов и отсортировать по номеру пары."""
    db, source = local_source
    db.query(ActiveScheduleSnapshot).delete()
    db.commit()
    first_scope = "all:2026-11-01:2026-11-30"
    second_scope = "all:2026-12-01:2026-12-31"
    first_snap = uuid4()
    second_snap = uuid4()
    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    db.add_all(
        [
            ScheduleSnapshot(
                id=first_snap, scope=first_scope, status="ready", started_at=now, completed_at=now
            ),
            ScheduleSnapshot(
                id=second_snap, scope=second_scope, status="ready", started_at=now, completed_at=now
            ),
            ActiveScheduleSnapshot(scope=first_scope, snapshot_id=first_snap),
            ActiveScheduleSnapshot(scope=second_scope, snapshot_id=second_snap),
            SnapshotScheduleEntry(
                snapshot_id=first_snap,
                source_id="100",
                lesson_date=date(2026, 11, 30),
                pair_number=2,
                week_parity="odd",
                lesson_type="lecture",
            ),
            SnapshotScheduleEntry(
                snapshot_id=first_snap,
                source_id="99",
                lesson_date=date(2026, 11, 30),
                pair_number=1,
                week_parity="odd",
                lesson_type="lecture",
            ),
            SnapshotScheduleEntry(
                snapshot_id=second_snap,
                source_id="101",
                lesson_date=date(2026, 12, 1),
                pair_number=1,
                week_parity="odd",
                lesson_type="practice",
            ),
        ]
    )
    db.flush()
    for snap, entry_id in ((first_snap, "100"), (first_snap, "99"), (second_snap, "101")):
        db.add_all(
            [
                SnapshotEntryAcademicGroup(snapshot_id=snap, entry_id=entry_id, group_id="10"),
                SnapshotEntryTeacher(snapshot_id=snap, entry_id=entry_id, teacher_id="20"),
                SnapshotEntryRoom(snapshot_id=snap, entry_id=entry_id, room_id="30"),
                SnapshotEntryDiscipline(snapshot_id=snap, entry_id=entry_id, discipline_id="40"),
            ]
        )
    db.commit()
    page1 = await fetch(source, date_from=date(2026, 11, 30), date_to=date(2026, 12, 1), limit=2)
    assert [(item.id, item.pair_number) for item in page1.items] == [("99", 1), ("100", 2)]
    assert page1.meta.next_cursor is not None
    page2 = await fetch(
        source,
        date_from=date(2026, 11, 30),
        date_to=date(2026, 12, 1),
        limit=2,
        cursor=page1.meta.next_cursor,
    )
    assert [(item.id, item.pair_number) for item in page2.items] == [("101", 1)]
    assert page2.meta.next_cursor is None


async def test_no_cancelled_history_is_reported_explicitly(local_source):
    """Не обещать историю отмен, которую Т2 пока не сохраняет."""
    _, source = local_source
    with pytest.raises(ApiError) as error:
        await fetch(source, include_cancelled=True)
    assert error.value.status_code == 501


async def test_database_error_returns_service_unavailable():
    """Скрыть внутренности ошибки БД за общей ошибкой 503."""
    repository = AsyncMock(spec=ScheduleRepository)
    repository.read_page.side_effect = SQLAlchemyError("Секретные подробности соединения")
    with pytest.raises(ApiError) as error:
        await fetch(LksScheduleSource(repository))
    assert error.value.code == "schedule_source_unavailable"
    assert error.value.detail is None


async def test_database_wait_is_bounded(monkeypatch):
    """Ограничить ожидание источника, включая получение соединения из пула."""
    monkeypatch.setattr(settings, "schedule_source_timeout_seconds", 0.001)
    repository = AsyncMock(spec=ScheduleRepository)

    async def delayed(**kwargs):
        await asyncio.sleep(1)

    repository.read_page.side_effect = delayed
    with pytest.raises(ApiError) as error:
        await fetch(LksScheduleSource(repository))
    assert error.value.status_code == 503


@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("date,pair_number", ["2", "1", "3", "6"]),
        ("date,-pair_number", ["1", "2", "3", "6"]),
        ("-date,pair_number", ["3", "6", "2", "1"]),
        ("-date,-pair_number", ["3", "6", "1", "2"]),
        ("pair_number,date", ["2", "3", "6", "1"]),
        ("pair_number", ["2", "3", "6", "1"]),
        ("-pair_number", ["1", "3", "6", "2"]),
        ("-pair_number,-date", ["1", "3", "6", "2"]),
        ("date", ["1", "2", "3", "6"]),
        ("-date", ["3", "6", "1", "2"]),
    ],
)
async def test_sorted_pages_have_no_gaps_or_duplicates(local_source, sort, expected):
    """Сохранить порядок и все занятия при пагинации по смешанным направлениям."""
    db, source = local_source
    first = db.query(SnapshotScheduleEntry).filter_by(source_id="1").one()
    first.pair_number = 3
    second = db.query(SnapshotScheduleEntry).filter_by(source_id="2").one()
    second.lesson_date = START
    third = db.query(SnapshotScheduleEntry).filter_by(source_id="3").one()
    third.pair_number = 2
    db.add(
        SnapshotScheduleEntry(
            snapshot_id=third.snapshot_id, source_id="6", lesson_date=END, pair_number=2, week_parity="odd"
        )
    )
    db.add(SnapshotEntryAcademicGroup(snapshot_id=third.snapshot_id, entry_id="6", group_id="10"))
    db.commit()
    ids = []
    cursor = None
    for _ in range(5):
        page = await fetch(source, sort=sort, cursor=cursor, limit=1)
        ids.extend(entry.id for entry in page.items)
        cursor = page.meta.next_cursor
        if cursor is None:
            break
    assert cursor is None
    assert ids == expected


async def test_newer_partial_snapshot_wins_in_long_period(local_source):
    """Исключить удалённое занятие и в списке на день, и в длинном периоде."""
    db, source = local_source
    newer = seed(db, scope=f"all:{START}:{START}", started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=newer).delete()
    db.commit()

    assert (await fetch(source, date_to=START)).items == []
    result = await fetch(source)
    assert [item.id for item in result.items] == ["2", "3"]
    assert (await source.fetch_entry("1")).items == []


async def test_cursor_is_compact_for_many_slices(local_source):
    """Продолжить чтение периода из 41 отдельного опубликованного дня."""
    db, source = local_source
    first = date(2027, 1, 1)
    for position in range(41):
        day = first + timedelta(days=position)
        snapshot_id = uuid4()
        db.add(
            ScheduleSnapshot(
                id=snapshot_id,
                scope=f"all:{day}:{day}",
                status="ready",
                started_at=datetime(2026, 11, 30, tzinfo=UTC),
                completed_at=datetime(2026, 11, 30, 1, tzinfo=UTC),
            )
        )
        db.add(ActiveScheduleSnapshot(scope=f"all:{day}:{day}", snapshot_id=snapshot_id))
        entry_id = str(position)
        db.add(
            SnapshotScheduleEntry(
                snapshot_id=snapshot_id,
                source_id=entry_id,
                lesson_date=day,
                pair_number=1,
                week_parity="every",
                lesson_type="lecture",
            )
        )
        db.add(SnapshotEntryAcademicGroup(snapshot_id=snapshot_id, entry_id=entry_id, group_id="10"))
    db.commit()
    args = {"date_from": first, "date_to": first + timedelta(days=40), "limit": 1}
    page = await fetch(source, **args)
    assert page.meta.next_cursor is not None and len(page.meta.next_cursor) <= 2048
    second = await fetch(source, **args, cursor=page.meta.next_cursor)
    assert [item.id for item in second.items] == ["1"]


@pytest.mark.parametrize("end_minutes", [500, 540])
async def test_invalid_interval_in_list_and_card(local_source, end_minutes):
    """Отклонить отрицательную и нулевую длительность занятия."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).filter_by(source_id="1").update({"end_minutes": end_minutes})
    db.commit()
    with pytest.raises(ApiError, match="Окончание"):
        await fetch(source)
    with pytest.raises(ApiError, match="Окончание"):
        await source.fetch_entry("1")


async def test_personal_snapshot_slices_never_use_common_data(local_source):
    """Собрать период из двух личных снимков и не подменить пропуск общим."""
    db, source = local_source
    seed(db, scope=f"student:77:{START}:{START}")
    tail = f"student:77:{START + timedelta(days=1)}:{END}"
    seed(db, scope=tail)
    result = await fetch(source, student_id="77")
    assert [item.id for item in result.items] == ["1", "2", "3"]
    db.query(ActiveScheduleSnapshot).filter_by(scope=tail).delete()
    db.commit()
    with pytest.raises(ApiError) as error:
        await fetch(source, student_id="77")
    assert error.value.code == "schedule_snapshot_missing"


async def test_cursor_cannot_change_sort_order(local_source):
    """Отклонить продолжение страницы с другой сортировкой."""
    _, source = local_source
    first = await fetch(source, limit=1)
    with pytest.raises(ValueError, match="Курсор"):
        await fetch(source, sort="-date", cursor=first.meta.next_cursor)


@pytest.mark.parametrize("value", [0, 11])
async def test_invalid_source_pair_is_not_a_client_error(local_source, value):
    """Сообщить о некорректном номере пары как об ошибке данных источника."""
    db, source = local_source
    db.query(SnapshotScheduleEntry).filter_by(source_id="1").one().pair_number = value
    db.commit()
    with pytest.raises(ApiError) as error:
        await fetch(source)
    assert error.value.status_code == 503
    assert error.value.code == "schedule_data_incomplete"


@pytest.mark.parametrize("role", ["student", "curator"])
async def test_entry_scoped_in_sql(local_source, role):
    """Не материализовать чужую карточку и разрешить подтверждённую группу."""
    _, source = local_source
    user = User("u", "u", (role,), schedule_group_ids=("11",))
    assert not (await source.fetch_entry("1", user=user)).items
    assert (await source.fetch_entry("4", user=user)).items[0].group.id == "11"


async def test_entry_multigroup_scope(local_source):
    """Разрешить вторую группу общей пары, не полагаясь на первый Ref."""
    db, source = local_source
    snapshot = db.query(ScheduleSnapshot).first()
    db.add(SnapshotEntryAcademicGroup(snapshot_id=snapshot.id, entry_id="1", group_id="11"))
    db.commit()
    user = User("u", "u", ("student",), schedule_group_ids=("11",))
    assert (await source.fetch_entry("1", user=user)).items[0].group.id == "11"


async def test_parent_card_uses_personal_snapshot_after_common_refresh(local_source):
    """Искать карточку ребёнка в его снимке даже при более новой общей публикации."""
    db, source = local_source
    personal = seed(
        db, scope="student:77:2026-11-01:2026-12-31", started_at=datetime(2026, 11, 29, 11, tzinfo=UTC)
    )
    seed(db, started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=personal, source_id="1").update({"pair_number": 2})
    db.commit()

    parent = User("p", "p", ("parent",), schedule_child_ids=("78", "77"))
    listed = await fetch(source, student_id="77")
    card = await source.fetch_entry("1", user=parent)
    assert card.items[0].pair_number == listed.items[0].pair_number == 2


async def test_parent_card_respects_newer_personal_publication(local_source):
    """Не возвращать личное занятие, удалённое новым снимком ребёнка."""
    db, source = local_source
    seed(db, scope="student:77:2026-11-01:2026-12-31")
    newer = seed(db, scope=f"student:77:{START}:{START}", started_at=datetime(2026, 11, 30, tzinfo=UTC))
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=newer, source_id="1").delete()
    db.commit()

    parent = User("p", "p", ("parent",), schedule_child_ids=("77",))
    assert (await source.fetch_entry("1", user=parent)).items == []


async def test_parent_id_in_another_child_snapshot_does_not_grant_access(local_source):
    """Наличие занятия в общих и чужих снимках не даёт прав на карточку."""
    db, source = local_source
    seed(db, scope="student:78:2026-11-01:2026-12-31")
    own = seed(db, scope="student:77:2026-11-01:2026-12-31")
    db.query(SnapshotScheduleEntry).filter_by(snapshot_id=own, source_id="1").delete()
    db.commit()

    parent = User("p", "p", ("parent",), schedule_child_ids=("77",))
    assert (await source.fetch_entry("1", user=parent)).items == []
