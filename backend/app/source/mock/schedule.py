"""Тестовый источник расписания для Т3, работающий без БД и Redis."""

from datetime import UTC, date, datetime
from operator import attrgetter
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.core.schedule_access import can_read_entry
from app.core.schedule_sort import DEFAULT_SCHEDULE_SORT, parse_schedule_sort
from app.schemas.common import PageMeta, Ref
from app.schemas.schedule import BellPair, BellSchedule, ScheduleEntry, ScheduleList, SourceInfo
from app.services.bell_schedule_service import BellScheduleResult

# Идентификаторы групп, первого преподавателя и аудитории совпадают с Т5.1.
GROUP_101_ID = "9167180b-d48f-4a43-8c7d-34f1ff25c7ee"
GROUP_102_ID = "3e2546a3-30b5-47da-bafd-e5be5acc30d4"
TEACHER_1_ID = "1edb7240-85b2-4a22-92df-68a8b4bd4241"
TEACHER_2_ID = "68e122ec-35c8-4f67-a324-367376967761"
ROOM_1_ID = "68cda925-f057-419b-b62b-f8b41b5be48f"
ROOM_2_ID = "60b6d6eb-ad5a-42ba-910b-33e62235ed01"
STUDENT_101_ID = "baf048e8-cf69-4a8f-8266-ea99784ed3ce"
STUDENT_102_ID = "f5511483-3f7c-4b7c-9129-c2df2652d92a"

_GROUPS = {
    GROUP_101_ID: Ref(id=GROUP_101_ID, name="ИОП-ИТ-24/1"),
    GROUP_102_ID: Ref(id=GROUP_102_ID, name="ИОП-ИТ-24/2"),
}
_TEACHERS = {
    TEACHER_1_ID: Ref(id=TEACHER_1_ID, name="Тестовый преподаватель 1"),
    TEACHER_2_ID: Ref(id=TEACHER_2_ID, name="Тестовый преподаватель 2"),
}
_ROOMS = {
    ROOM_1_ID: Ref(id=ROOM_1_ID, name="К_1"),
    ROOM_2_ID: Ref(id=ROOM_2_ID, name="К_2"),
}
_STUDENT_GROUPS = {
    STUDENT_101_ID: GROUP_101_ID,
    STUDENT_102_ID: GROUP_102_ID,
}
_DISCIPLINE = Ref(id="7a7f4b9d-e63c-4bb0-8128-228459bc7765", name="Математика (тестовая)")
_UPDATED_AT = datetime(2026, 11, 28, 9, tzinfo=UTC)


def _lesson(
    entry_id: str,
    day: date,
    pair: int,
    group_id: str,
    teacher_id: str,
    room_id: str,
    lesson_type: str,
    *,
    cancelled: bool = False,
) -> ScheduleEntry:
    """Создать занятие с фиксированными данными для проверки фильтров."""
    times = {1: ("09:00", "10:30"), 2: ("10:40", "12:10"), 3: ("13:00", "14:30")}
    start, end = times[pair]
    return ScheduleEntry(
        id=entry_id,
        date=day,
        pair_number=pair,
        starts_at=start,
        ends_at=end,
        lesson_type=lesson_type,
        discipline=_DISCIPLINE,
        group=_GROUPS[group_id],
        teacher=_TEACHERS[teacher_id],
        room=_ROOMS[room_id],
        is_cancelled=cancelled,
        cancellation_reason="Тестовая отмена" if cancelled else None,
        source=SourceInfo(system="mock", updated_at=_UPDATED_AT),
    )


_ENTRIES = (
    _lesson("mock-001", date(2026, 11, 30), 1, GROUP_101_ID, TEACHER_1_ID, ROOM_1_ID, "lecture"),
    _lesson("mock-002", date(2026, 11, 30), 2, GROUP_102_ID, TEACHER_2_ID, ROOM_2_ID, "practice"),
    _lesson("mock-003", date(2026, 12, 1), 1, GROUP_101_ID, TEACHER_2_ID, ROOM_2_ID, "practice"),
    _lesson("mock-004", date(2026, 12, 1), 2, GROUP_101_ID, TEACHER_1_ID, ROOM_1_ID, "lab", cancelled=True),
    _lesson("mock-005", date(2026, 12, 2), 3, GROUP_102_ID, TEACHER_1_ID, ROOM_1_ID, "lecture"),
    _lesson("mock-006", date(2026, 12, 7), 1, GROUP_101_ID, TEACHER_1_ID, ROOM_2_ID, "lecture"),
)


class MockScheduleSource:
    """Выборки тестовых занятий; available=False имитирует отказ источника.

    Период включает обе границы. Заданные фильтры объединяются через И.
    В этой заглушке студент посещает все занятия своей тестовой группы.
    Проверка прав выполняется вызывающим сервисом до обращения к источнику.
    Формат view и область доступа относятся к сервису/API, а не к выборке.
    """

    def __init__(self) -> None:
        """Создать доступный тестовый источник."""
        self.available = True

    async def confirm_bells(self, cached: BellScheduleResult) -> BellScheduleResult:
        """Подтвердить доступность неизменяемого тестового каталога."""
        if not self.available:
            raise ConnectionError("Тестовый источник недоступен")
        return cached

    async def fetch_bells(self) -> BellScheduleResult:
        """Вернуть отдельный тестовый каталог без зависимости от выборки занятий."""
        if not self.available:
            raise ConnectionError("Тестовый источник недоступен")
        return BellScheduleResult(
            revision=UUID(int=1),
            data_as_of=datetime.now(UTC),
            is_stale=False,
            schedules=[
                BellSchedule(
                    id="7",
                    name="Сетка 7",
                    pairs=[
                        BellPair(number=1, starts_at="09:00", ends_at="10:30"),
                        BellPair(number=2, starts_at="10:40", ends_at="12:10"),
                        BellPair(number=3, starts_at="13:00", ends_at="14:30"),
                    ],
                ),
                BellSchedule(id="12", name="Сетка 12", pairs=[]),
            ],
        )

    async def room_exists(self, room_id: str) -> bool:
        """Проверить аудиторию по справочнику тестового источника."""
        if not self.available:
            raise ConnectionError("Тестовый источник расписания недоступен")
        return room_id in _ROOMS

    async def fetch_entry(self, entry_id: str, *, user: User | None = None) -> ScheduleList:
        """Получить независимую карточку активного тестового занятия по исходному ID."""
        if not self.available:
            raise ConnectionError("Тестовый источник расписания недоступен")
        item = next((item for item in _ENTRIES if item.id == entry_id and not item.is_cancelled), None)
        items = []
        if item is not None and user is not None and not can_read_entry(user, item):
            child_groups = {_STUDENT_GROUPS.get(child) for child in user.schedule_child_ids}
            if "parent" not in user.roles or item.group is None or item.group.id not in child_groups:
                raise ApiError(403, "insufficient_scope", "Занятие вне разрешённой области")
        if item is not None:
            copied = item.model_copy(deep=True)
            copied.source.fetched_at = datetime.now(UTC)
            items.append(copied)
        return ScheduleList(items=items, meta=PageMeta(limit=1))

    async def fetch(
        self,
        *,
        date_from: date,
        date_to: date,
        group_id: str | None = None,
        teacher_id: str | None = None,
        room_id: str | None = None,
        student_id: str | None = None,
        lesson_type: str | None = None,
        include_cancelled: bool = False,
        limit: int = 50,
        cursor: str | None = None,
        sort: str = DEFAULT_SCHEDULE_SORT,
    ) -> ScheduleList:
        """Вернуть независимую страницу занятий или ошибку при неверных параметрах."""
        if date_from > date_to:
            raise ValueError("Начало периода должно быть не позже окончания")
        if not any((group_id, teacher_id, room_id, student_id)):
            raise ValueError("Нужен фильтр группы, преподавателя, аудитории или студента")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("Размер страницы должен быть от 1 до 200")
        if not self.available:
            raise ConnectionError("Тестовый источник расписания недоступен")

        selected: list[ScheduleEntry] = []
        for entry in _ENTRIES:
            if not date_from <= entry.date <= date_to:
                continue
            if entry.is_cancelled and not include_cancelled:
                continue
            references = ((group_id, entry.group), (teacher_id, entry.teacher), (room_id, entry.room))
            if any(value is not None and (ref is None or ref.id != value) for value, ref in references):
                continue
            if student_id is not None and (
                entry.group is None or entry.group.id != _STUDENT_GROUPS.get(student_id)
            ):
                continue
            if lesson_type is not None and entry.lesson_type != lesson_type:
                continue
            selected.append(entry)

        selected.sort(key=lambda entry: entry.id)
        for field, descending in reversed(parse_schedule_sort(sort)):
            selected.sort(key=attrgetter(field), reverse=descending)
        total = len(selected)
        start = 0
        if cursor is not None:
            ids = [entry.id for entry in selected]
            if cursor not in ids:
                raise ValueError("Курсор не принадлежит этой тестовой выборке")
            start = ids.index(cursor) + 1
        page = selected[start : start + limit]
        next_cursor = page[-1].id if start + len(page) < total and page else None
        fetched_at = datetime.now(UTC)
        items = [entry.model_copy(deep=True) for entry in page]
        for item in items:
            item.source.fetched_at = fetched_at
        return ScheduleList(items=items, meta=PageMeta(total=total, limit=limit, next_cursor=next_cursor))
