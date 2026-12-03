"""Сценарии работы с журналом и правила доступа."""

from datetime import date
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.models.journal import Lesson
from app.repositories.journal_repository import JournalRepository, OfferingReadScope
from app.schemas.common import PageMeta
from app.schemas.journal import LessonCreate, LessonFields, LessonResponse, OfferingList
from app.services.schedule_service import ScheduleService


def _teacher_id(user: User) -> UUID | None:
    try:
        return UUID(user.id)
    except ValueError:
        return None


def _lesson_response(lesson: Lesson, *, closed: bool) -> LessonResponse:
    fields = LessonFields.model_validate(lesson, from_attributes=True)
    return LessonResponse(**fields.model_dump(), closed=closed)


async def _check_scheduled_lesson(
    schedule: ScheduleService | None, entry_id: str, group_id: str, data: LessonCreate
) -> None:
    if data.extra or not 1 <= len(entry_id) <= 64 or "\x00" in entry_id:
        raise ApiError(422, "business_rule_violation", "Некорректная ссылка на пару расписания")
    if schedule is None:
        raise ApiError(503, "schedule_source_unavailable", "Источник расписания недоступен")

    # Область берётся из дисциплины. Источник подставит нужную группу и для поточной пары.
    scope = User(id="", login="", roles=("curator",), schedule_group_ids=(group_id,))
    try:
        result = await schedule.read_entry(entry_id, user=scope)
    except ConnectionError as exc:
        raise ApiError(503, "schedule_source_unavailable", "Источник расписания недоступен") from exc
    except ApiError as exc:
        if exc.status_code != 403 or exc.code != "insufficient_scope":
            raise
        raise ApiError(422, "business_rule_violation", "Пара относится к другой группе") from exc

    if not any(
        entry.id == entry_id
        and not entry.is_cancelled
        and entry.group is not None
        and entry.group.id == group_id
        and entry.date == data.date
        and entry.pair_number == data.pair_number
        for entry in result.schedule.items
    ):
        raise ApiError(422, "business_rule_violation", "Пара не найдена или не совпадает с занятием")


def offering_read_scope(user: User) -> OfferingReadScope:
    """Определить область чтения из серверного контекста пользователя."""
    roles = set(user.roles)
    if roles & {"methodist", "admin"}:
        return OfferingReadScope(unrestricted=True)
    if not roles & {"teacher", "student", "curator", "parent"}:
        raise ApiError(403, "insufficient_scope", "Нет доступа к журналу")

    groups = set(user.schedule_group_ids) if roles & {"student", "curator"} else set()
    if "parent" in roles and user.schedule_child_ids:
        groups.update(user.journal_child_group_ids)

    teacher_id = _teacher_id(user) if "teacher" in roles else None
    return OfferingReadScope(teacher_id=teacher_id, group_ids=frozenset(groups))


class JournalService:
    def __init__(self, repository: JournalRepository) -> None:
        self._repository = repository

    async def list_offerings(
        self,
        user: User,
        *,
        group_id: str | None,
        teacher_id: UUID | None,
        period_id: UUID | None,
    ) -> OfferingList:
        items = await self._repository.list_offerings(
            offering_read_scope(user), group_id=group_id, teacher_id=teacher_id, period_id=period_id
        )
        return OfferingList(items=items, meta=PageMeta(next_cursor=None, total=len(items), limit=50))

    async def list_lessons(
        self, user: User, offering_id: UUID, *, date_from: date | None, date_to: date | None
    ) -> list[LessonResponse]:
        scope = offering_read_scope(user)
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ApiError(400, "validation_error", "Дата начала позже даты окончания")

        result = await self._repository.list_lessons(offering_id, scope, date_from=date_from, date_to=date_to)
        if result is None:
            raise ApiError(404, "not_found", "Дисциплина журнала не найдена")
        if not result.allowed:
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")

        return [_lesson_response(lesson, closed=result.closed) for lesson in result.lessons]

    async def create_lesson(
        self, user: User, offering_id: UUID, data: LessonCreate, schedule: ScheduleService | None
    ) -> LessonResponse:
        is_methodist = "methodist" in user.roles
        if not is_methodist and "teacher" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Нет прав на создание занятия")
        offering = await self._repository.get_offering(offering_id)
        if offering is None:
            raise ApiError(404, "not_found", "Дисциплина журнала не найдена")
        if not is_methodist and _teacher_id(user) != offering.teacher_id:
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")

        entry_id = data.schedule_entry_external_id
        if entry_id is not None:
            await _check_scheduled_lesson(schedule, entry_id, offering.group_id, data)

        lesson = Lesson(offering_id=offering_id, extra=entry_id is None, **data.model_dump(exclude={"extra"}))
        await self._repository.create_lesson(lesson)
        return _lesson_response(lesson, closed=False)
