"""Сценарии работы с журналом."""

import hashlib
from datetime import date
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.core.journal_access import journal_read_scope
from app.models.journal import Lesson
from app.repositories.journal_repository import JournalRepository
from app.schemas.common import PageMeta
from app.schemas.journal import LessonResponse, OfferingList


def _lesson_response(lesson: Lesson, *, closed: bool) -> LessonResponse:
    response = LessonResponse.model_validate(
        {
            "id": lesson.id,
            "offering_id": lesson.offering_id,
            "schedule_entry_external_id": lesson.schedule_entry_external_id,
            "date": lesson.date,
            "pair_number": lesson.pair_number,
            "lesson_type": lesson.lesson_type,
            "topic": lesson.topic,
            "homework": lesson.homework,
            "extra": lesson.extra,
            "closed": closed,
            "etag": "",
        }
    )
    digest = hashlib.sha256(response.model_dump_json(exclude={"etag"}).encode("utf-8")).hexdigest()
    response.etag = f'"{digest}"'
    return response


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
        scope = journal_read_scope(user)
        items = await self._repository.list_offerings(
            scope, group_id=group_id, teacher_id=teacher_id, period_id=period_id
        )
        return OfferingList(items=items, meta=PageMeta(next_cursor=None, total=len(items), limit=50))

    async def list_lessons(
        self, user: User, offering_id: UUID, *, date_from: date | None, date_to: date | None
    ) -> list[LessonResponse]:
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ApiError(400, "validation_error", "Начало периода должно быть не позже окончания")
        scope = journal_read_scope(user)
        offering = await self._repository.get_offering(offering_id)
        if offering is None:
            raise ApiError(404, "not_found", "Дисциплина журнала не найдена")
        if not scope.allows(offering.teacher_id, offering.group_id):
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")
        lessons = await self._repository.list_lessons(offering_id, date_from=date_from, date_to=date_to)
        closed = bool(lessons) and await self._repository.is_closed(offering)
        return [_lesson_response(lesson, closed=closed) for lesson in lessons]
