"""Доступ к БД ЛКС (схема education). Реализация — T6–T10."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal import Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher
from app.repositories.dictionary_read import dictionary_ids_by_guid
from app.schemas.common import Ref
from app.schemas.journal import OfferingResponse


@dataclass(frozen=True)
class OfferingReadScope:
    """Учебные группы и преподаватель, по которым разрешено чтение."""

    unrestricted: bool = False
    teacher_id: UUID | None = None
    group_ids: frozenset[str] = frozenset()


def _ref(record_id: UUID | str, name: str | None) -> Ref:
    identifier = str(record_id)
    return Ref(id=identifier, name=(name or "").strip() or identifier)


class JournalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_offerings(
        self,
        scope: OfferingReadScope,
        *,
        group_id: str | None = None,
        teacher_id: UUID | None = None,
        period_id: UUID | None = None,
    ) -> list[OfferingResponse]:
        """Прочитать доступные записи и дополнить их названиями из БД ЛКС."""
        if not scope.unrestricted and scope.teacher_id is None and not scope.group_ids:
            return []

        disciplines = dictionary_ids_by_guid("discipline")
        teachers = dictionary_ids_by_guid("teacher")
        discipline_guid = func.replace(cast(Offering.curriculum_unit_id, String), "-", "")
        teacher_guid = func.replace(cast(Offering.teacher_id, String), "-", "")
        statement = (
            select(Offering, ScheduleGroup, ScheduleDiscipline, ScheduleTeacher)
            .outerjoin(ScheduleGroup, Offering.group_id == ScheduleGroup.source_id)
            .outerjoin(disciplines, disciplines.c.guid == discipline_guid)
            .outerjoin(ScheduleDiscipline, ScheduleDiscipline.source_id == disciplines.c.source_id)
            .outerjoin(teachers, teachers.c.guid == teacher_guid)
            .outerjoin(ScheduleTeacher, ScheduleTeacher.source_id == teachers.c.source_id)
            .order_by(Offering.id)
        )
        if not scope.unrestricted:
            statement = statement.where(
                or_(Offering.teacher_id == scope.teacher_id, Offering.group_id.in_(scope.group_ids))
            )
        if group_id is not None:
            statement = statement.where(Offering.group_id == group_id)
        if teacher_id is not None:
            statement = statement.where(Offering.teacher_id == teacher_id)
        if period_id is not None:
            statement = statement.where(Offering.period_id == period_id)

        items = []
        for offering, group, discipline, teacher in await self._session.execute(statement):
            group_name = ((group.title or "").strip() or group.short_title) if group else None
            teacher_name = (
                " ".join(
                    part.strip()
                    for part in (teacher.last_name, teacher.first_name, teacher.middle_name)
                    if part and part.strip()
                )
                if teacher
                else None
            )
            item = OfferingResponse(
                id=offering.id,
                discipline=_ref(
                    discipline.source_id if discipline else offering.curriculum_unit_id,
                    discipline.title if discipline else None,
                ),
                group=_ref(offering.group_id, group_name),
                teacher=_ref(offering.teacher_id, teacher_name),
                period=_ref(offering.period_id, None),
            )
            if offering.grading_scale_id is not None:
                item.grading_scale_id = offering.grading_scale_id
            items.append(item)
        return items

    async def list_lessons(
        self,
        offering_id: UUID,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[tuple[Lesson, bool]]:
        """Прочитать занятия и признак закрытия ведомости за период дисциплины."""
        latest_status = (
            select(Statement.status)
            .where(Statement.offering_id == Offering.id, Statement.period_id == Offering.period_id)
            .order_by(Statement.version.desc())
            .limit(1)
            .scalar_subquery()
        )
        closed = func.coalesce(latest_status.in_(("closed", "signed")), False)
        statement = (
            select(Lesson, closed)
            .join(Offering, Offering.id == Lesson.offering_id)
            .where(Lesson.offering_id == offering_id)
            .order_by(Lesson.date, Lesson.pair_number, Lesson.id)
        )
        if date_from is not None:
            statement = statement.where(Lesson.date >= date_from)
        if date_to is not None:
            statement = statement.where(Lesson.date <= date_to)

        result = await self._session.execute(statement)
        return [(lesson, is_closed) for lesson, is_closed in result]

    async def upsert_grades(self, offering_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError("T8.2")
