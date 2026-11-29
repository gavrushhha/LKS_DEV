"""Фильтры, страницы и сбои тестового источника расписания Т3."""

from datetime import date

import pytest

from app.source.mock.schedule import (
    GROUP_101_ID,
    GROUP_102_ID,
    ROOM_1_ID,
    STUDENT_101_ID,
    TEACHER_1_ID,
    MockScheduleSource,
)

START = date(2026, 11, 30)
END = date(2026, 12, 7)


@pytest.mark.parametrize(
    ("group_id", "group_name", "entry_ids"),
    [
        (GROUP_101_ID, "ИОП-ИТ-24/1", ["mock-001", "mock-003", "mock-006"]),
        (GROUP_102_ID, "ИОП-ИТ-24/2", ["mock-002", "mock-005"]),
    ],
)
async def test_groups_match_source(group_id: str, group_name: str, entry_ids: list[str]) -> None:
    source = MockScheduleSource()
    result = await source.fetch(date_from=START, date_to=END, group_id=group_id)
    assert [entry.id for entry in result.items] == entry_ids
    for entry in result.items:
        assert entry.group is not None
        assert entry.group.id == group_id
        assert entry.group.name == group_name


async def test_group_and_date_boundaries() -> None:
    source = MockScheduleSource()
    result = await source.fetch(date_from=START, date_to=END, group_id=GROUP_101_ID)
    assert [entry.id for entry in result.items] == ["mock-001", "mock-003", "mock-006"]
    assert result.meta.total == 3
    assert result.meta.next_cursor is None
    assert all(entry.source.system == "mock" for entry in result.items)
    assert all(entry.source.fetched_at is not None for entry in result.items)
    day = await source.fetch(date_from=START, date_to=START, group_id=GROUP_101_ID)
    assert [entry.id for entry in day.items] == ["mock-001"]


async def test_teacher_room_and_student_filters() -> None:
    source = MockScheduleSource()
    teacher = await source.fetch(date_from=START, date_to=END, teacher_id=TEACHER_1_ID)
    room = await source.fetch(date_from=START, date_to=END, room_id=ROOM_1_ID)
    student = await source.fetch(date_from=START, date_to=END, student_id=STUDENT_101_ID)
    assert [entry.id for entry in teacher.items] == ["mock-001", "mock-005", "mock-006"]
    assert [entry.id for entry in room.items] == ["mock-001", "mock-005"]
    assert [entry.id for entry in student.items] == ["mock-001", "mock-003", "mock-006"]


async def test_filters_are_combined() -> None:
    source = MockScheduleSource()
    result = await source.fetch(
        date_from=START,
        date_to=END,
        group_id=GROUP_102_ID,
        teacher_id=TEACHER_1_ID,
        room_id=ROOM_1_ID,
        lesson_type="lecture",
    )
    assert [entry.id for entry in result.items] == ["mock-005"]
    mismatch = await source.fetch(
        date_from=START, date_to=END, group_id=GROUP_102_ID, student_id=STUDENT_101_ID
    )
    assert mismatch.items == []


async def test_cancelled_lessons_are_opt_in() -> None:
    source = MockScheduleSource()
    hidden = await source.fetch(date_from=START, date_to=END, group_id=GROUP_101_ID, lesson_type="lab")
    shown = await source.fetch(
        date_from=START,
        date_to=END,
        group_id=GROUP_101_ID,
        lesson_type="lab",
        include_cancelled=True,
    )
    assert hidden.items == []
    assert [entry.id for entry in shown.items] == ["mock-004"]
    assert shown.items[0].is_cancelled
    assert shown.items[0].cancellation_reason


async def test_empty_result_is_a_success() -> None:
    source = MockScheduleSource()
    unknown = await source.fetch(date_from=START, date_to=END, group_id="unknown")
    outside = await source.fetch(date_from=date(2030, 1, 1), date_to=date(2030, 1, 2), group_id=GROUP_101_ID)
    for result in (unknown, outside):
        assert result.items == []
        assert result.meta.total == 0
        assert result.meta.next_cursor is None


async def test_pagination_has_no_gaps_or_duplicates() -> None:
    source = MockScheduleSource()
    ids: list[str] = []
    cursor = None
    for _ in range(3):
        result = await source.fetch(
            date_from=START, date_to=END, group_id=GROUP_101_ID, limit=1, cursor=cursor
        )
        assert result.meta.total == 3
        assert result.meta.limit == 1
        ids.extend(entry.id for entry in result.items)
        cursor = result.meta.next_cursor
    assert ids == ["mock-001", "mock-003", "mock-006"]
    assert cursor is None
    with pytest.raises(ValueError, match="Курсор"):
        await source.fetch(date_from=START, date_to=END, group_id=GROUP_102_ID, cursor="mock-001")


async def test_failure_and_recovery() -> None:
    source = MockScheduleSource()
    source.available = False
    with pytest.raises(ConnectionError, match="недоступен"):
        await source.fetch(date_from=START, date_to=END, group_id=GROUP_101_ID)
    source.available = True
    assert (await source.fetch(date_from=START, date_to=END, group_id=GROUP_101_ID)).items


async def test_results_do_not_mutate_future_responses() -> None:
    source = MockScheduleSource()
    first = await source.fetch(date_from=START, date_to=END, group_id=GROUP_101_ID)
    first.items[0].source.system = "changed"
    assert first.items[0].group is not None
    original_group = first.items[0].group.model_copy(deep=True)
    first.items[0].group.name = "changed"
    second = await source.fetch(date_from=START, date_to=END, group_id=GROUP_101_ID)
    assert second.items[0].source.system == "mock"
    assert second.items[0].group is not None
    assert second.items[0].group == original_group


@pytest.mark.parametrize("limit", [0, 201, True])
async def test_invalid_page_size(limit: int) -> None:
    with pytest.raises(ValueError, match="Размер страницы"):
        await MockScheduleSource().fetch(date_from=START, date_to=END, group_id=GROUP_101_ID, limit=limit)


async def test_invalid_period_and_missing_filter() -> None:
    source = MockScheduleSource()
    with pytest.raises(ValueError, match="Начало периода"):
        await source.fetch(date_from=END, date_to=START, group_id=GROUP_101_ID)
    with pytest.raises(ValueError, match="Нужен фильтр"):
        await source.fetch(date_from=START, date_to=END)
