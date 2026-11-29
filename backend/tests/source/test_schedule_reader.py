"""Тесты модуля schedule_reader."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.source.tandem import queries
from app.source.tandem.client import TandemClient
from app.source.tandem.schedule_reader import TandemScheduleReader


async def test_consistent_empty_page_keeps_marker():
    client = AsyncMock(spec=TandemClient)
    client.fetch.return_value = [{"id": None, "_source_snapshot": "10:11:"}]
    rows, marker = await TandemScheduleReader(client).fetch_all_consistent_page(
        date(2026, 12, 7), date(2026, 12, 7), after_date=date(2026, 12, 7)
    )
    assert rows == []
    assert marker == "10:11:"
    assert "pg_current_snapshot()" in client.fetch.await_args.args[0]


async def test_fetch_bounds_rejects_datetime():
    client = AsyncMock(spec=TandemClient)
    client.fetch.return_value = [{"first_date": datetime(2026, 1, 1), "last_date": date(2026, 1, 2)}]
    with pytest.raises(ValueError):
        await TandemScheduleReader(client).fetch_bounds()


@pytest.mark.parametrize(
    ("kind", "query"),
    [
        ("group", queries.SCHEDULE_BY_GROUP),
        ("teacher", queries.SCHEDULE_BY_TEACHER),
        ("room", queries.SCHEDULE_BY_ROOM),
        ("student", queries.SCHEDULE_BY_STUDENT),
    ],
)
async def test_fetch_uses_filter_and_parameters(kind, query):
    client = AsyncMock(spec=TandemClient)
    client.fetch.return_value = [{"id": 5}]
    start, end = date(2026, 1, 1), date(2026, 1, 15)
    result = await TandemScheduleReader(client).fetch(kind, 42, start, end, 20)
    assert result == [{"id": 5}]
    client.fetch.assert_awaited_once_with(query, 42, start, end, 20)


@pytest.mark.parametrize(
    ("kind", "source_id", "start", "end", "limit"),
    [
        ("bad", 1, date(2026, 1, 1), date(2026, 1, 2), 1),
        ("group", 0, date(2026, 1, 1), date(2026, 1, 2), 1),
        ("group", 1, date(2026, 1, 2), date(2026, 1, 1), 1),
        ("group", 1, date(2026, 1, 1), date(2026, 8, 1), 1),
        ("group", 1, date(2026, 1, 1), date(2026, 1, 2), 201),
    ],
)
async def test_invalid_filter_never_queries_source(kind, source_id, start, end, limit):
    client = AsyncMock(spec=TandemClient)
    with pytest.raises(ValueError):
        await TandemScheduleReader(client).fetch(kind, source_id, start, end, limit)
    client.fetch.assert_not_awaited()


async def test_period_limit_counts_both_dates():
    client = AsyncMock(spec=TandemClient)
    reader = TandemScheduleReader(client)
    start = date(2026, 1, 1)
    await reader.fetch("group", 1, start, start + timedelta(days=settings.allowed_period_days - 1))
    client.fetch.assert_awaited_once()
    with pytest.raises(ValueError):
        await reader.fetch("group", 1, start, start + timedelta(days=settings.allowed_period_days))
    assert client.fetch.await_count == 1


async def test_fetch_core_converts_rows_from_source():
    client = AsyncMock(spec=TandemClient)
    client.fetch.return_value = [
        {
            "id": 123,
            "date_p": date(2026, 12, 7),
            "bellentrynumber_p": 1,
            "starttime_p": 525,
            "endtime_p": 605,
            "sysupdatedate_p": None,
        }
    ]
    result = await TandemScheduleReader(client).fetch_core("group", 42, date(2026, 12, 7), date(2026, 12, 7))
    assert len(result) == 1
    assert (result[0].id, result[0].starts_at, result[0].ends_at) == ("123", "08:45", "10:05")
    assert result[0].fetched_at.utcoffset() == timedelta(0)


async def test_fetch_mapped_preserves_all_links_and_unknown_fields():
    """Проверить пакетное чтение названий и отсутствие выдуманных значений."""
    client = AsyncMock(spec=TandemClient)
    source = {
        "id": 123,
        "date_p": date(2026, 12, 7),
        "bellentrynumber_p": None,
        "starttime_p": 720,
        "endtime_p": 750,
        "sysupdatedate_p": None,
        "lesson_type_codes": ["6"],
        "week_alternation_codes": ["2"],
        "activity_p": None,
        "pps_p": None,
        "students_p": None,
        "place_p": None,
        "teacher_ids": [11, 12],
        "room_ids": [21],
        "study_group_ids": [31],
        "academic_group_ids": [51, 52],
        "discipline_ids": [41],
    }
    client.fetch.side_effect = [
        [source],
        [
            {"kind": "teacher", "source_id": 11, "name": "Преподаватель"},
            {"kind": "room", "source_id": 21, "name": "101"},
            {"kind": "study_group", "source_id": 31, "name": "Поток"},
            {"kind": "academic_group", "source_id": 51, "name": "Группа"},
            {"kind": "discipline", "source_id": 41, "name": "Дисциплина"},
        ],
    ]
    result = await TandemScheduleReader(client).fetch_mapped(
        "group", 42, date(2026, 12, 7), date(2026, 12, 7)
    )
    item = result[0]
    assert item.core.pair_number is None and item.core.lesson_type == "other"
    assert item.week_parity == "odd" and item.is_cancelled is False and item.subgroup is None
    assert {(x.kind, x.source_id, x.name) for x in item.references} == {
        ("teacher", "11", "Преподаватель"),
        ("teacher", "12", None),
        ("room", "21", "101"),
        ("study_group", "31", "Поток"),
        ("academic_group", "51", "Группа"),
        ("academic_group", "52", None),
        ("discipline", "41", "Дисциплина"),
    }
    assert client.fetch.await_args_list[1].args == (
        queries.SCHEDULE_REFERENCE_NAMES,
        [11, 12],
        [21],
        [31],
        [41],
        [51, 52],
    )


async def test_fetch_mapped_computes_links_once_per_row(monkeypatch):
    """Проверить однократный разбор связей на строку при пакетном маппинге."""
    from app.source.tandem import mapping as mapping_module
    from app.source.tandem import schedule_reader as reader_module

    schedule_calls = 0
    academic_calls = 0
    orig_schedule_links = mapping_module.map_schedule_links
    orig_academic_links = mapping_module.map_academic_group_links

    def spy_schedule_links(row):
        nonlocal schedule_calls
        schedule_calls += 1
        return orig_schedule_links(row)

    def spy_academic_links(row):
        nonlocal academic_calls
        academic_calls += 1
        return orig_academic_links(row)

    monkeypatch.setattr(reader_module, "map_schedule_links", spy_schedule_links)
    monkeypatch.setattr(mapping_module, "map_schedule_links", spy_schedule_links)
    monkeypatch.setattr(reader_module, "map_academic_group_links", spy_academic_links)
    monkeypatch.setattr(mapping_module, "map_academic_group_links", spy_academic_links)

    rows = [
        {
            "id": idx,
            "date_p": date(2026, 12, 7),
            "bellentrynumber_p": 1,
            "starttime_p": 525,
            "endtime_p": 605,
            "sysupdatedate_p": None,
            "lesson_type_codes": ["alt.practice"],
            "week_alternation_codes": ["1"],
            "activity_p": None,
            "pps_p": None,
            "students_p": None,
            "place_p": None,
            "teacher_ids": [10 + idx],
            "room_ids": [],
            "study_group_ids": [],
            "academic_group_ids": [50 + idx],
            "discipline_ids": [],
        }
        for idx in (1, 2)
    ]
    client = AsyncMock(spec=TandemClient)
    client.fetch.side_effect = [rows, []]

    result = await TandemScheduleReader(client).fetch_mapped(
        "group", 42, date(2026, 12, 7), date(2026, 12, 7)
    )

    assert len(result) == 2
    assert schedule_calls == 2
    assert academic_calls == 2


async def test_fetch_mapped_empty_result_uses_one_query():
    """Не обращаться к справочникам при отсутствии занятий."""
    client = AsyncMock(spec=TandemClient)
    client.fetch.return_value = []
    assert (
        await TandemScheduleReader(client).fetch_mapped("group", 42, date(2026, 12, 7), date(2026, 12, 7))
        == []
    )
    assert client.fetch.await_count == 1


async def test_historical_groups_reads_ids_for_event_and_date():
    """Передать дату занятия и сохранить все группы из результата."""
    client = AsyncMock(spec=TandemClient)
    client.fetch.return_value = [{"group_id": 12}, {"group_id": 34}]
    event_date = date(2026, 12, 7)
    result = await TandemScheduleReader(client).fetch_historical_group_ids(42, event_date)
    assert result == ("12", "34")
    client.fetch.assert_awaited_once_with(queries.HISTORICAL_EVENT_GROUPS, 42, event_date)


async def test_historical_groups_rejects_invalid_request_before_query():
    """Не запрашивать источник при ошибочных параметрах."""
    client = AsyncMock(spec=TandemClient)
    reader = TandemScheduleReader(client)
    with pytest.raises(ValueError):
        await reader.fetch_historical_group_ids(True, date(2026, 12, 7))
    with pytest.raises(ValueError):
        await reader.fetch_historical_group_ids(42, None)
    client.fetch.assert_not_awaited()
