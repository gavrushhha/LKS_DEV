"""Доступ к журналу и справочникам БД ЛКС."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.journal_access import JournalScope
from app.models.journal import Lesson, Offering, Statement
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher
from app.schemas.common import Ref
from app.schemas.journal import OfferingResponse


def _ref(record_id: UUID | str, name: str | None) -> Ref:
    identifier = str(record_id)
    return Ref(id=identifier, name=(name or "").strip() or identifier)


class JournalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_offerings(
        self,
        scope: JournalScope,
        *,
        group_id: str | None,
        teacher_id: UUID | None,
        period_id: UUID | None,
    ) -> list[OfferingResponse]:
        """Прочитать только записи в разрешённой области и подобрать названия из справочников."""
        discipline_guid = func.replace(func.lower(ScheduleDiscipline.source_guid), "-", "")
        discipline_ids = (
            select(discipline_guid.label("guid"), func.min(ScheduleDiscipline.source_id).label("source_id"))
            .where(ScheduleDiscipline.source_guid.is_not(None))
            .group_by(discipline_guid)
            .subquery()
        )
        teacher_guid = func.replace(func.lower(ScheduleTeacher.role_guid), "-", "")
        teacher_ids = (
            select(teacher_guid.label("guid"), func.min(ScheduleTeacher.source_id).label("source_id"))
            .where(ScheduleTeacher.role_guid.is_not(None))
            .group_by(teacher_guid)
            .subquery()
        )
        statement = (
            select(Offering, ScheduleGroup, ScheduleDiscipline, ScheduleTeacher)
            .outerjoin(ScheduleGroup, Offering.group_id == ScheduleGroup.source_id)
            .outerjoin(
                discipline_ids,
                discipline_ids.c.guid == func.replace(cast(Offering.curriculum_unit_id, String), "-", ""),
            )
            .outerjoin(ScheduleDiscipline, ScheduleDiscipline.source_id == discipline_ids.c.source_id)
            .outerjoin(
                teacher_ids, teacher_ids.c.guid == func.replace(cast(Offering.teacher_id, String), "-", "")
            )
            .outerjoin(ScheduleTeacher, ScheduleTeacher.source_id == teacher_ids.c.source_id)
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
                    offering.curriculum_unit_id if discipline is None else discipline.source_id,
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

    async def get_offering(self, offering_id: UUID) -> Offering | None:
        return await self._session.get(Offering, offering_id)

    async def list_lessons(
        self, offering_id: UUID, *, date_from: date | None, date_to: date | None
    ) -> list[Lesson]:
        statement = (
            select(Lesson)
            .where(Lesson.offering_id == offering_id)
            .order_by(Lesson.date, Lesson.pair_number, Lesson.id)
        )
        if date_from is not None:
            statement = statement.where(Lesson.date >= date_from)
        if date_to is not None:
            statement = statement.where(Lesson.date <= date_to)
        return list((await self._session.scalars(statement)).all())

    async def is_closed(self, offering: Offering) -> bool:
        """Закрытие действует на всю дисциплину в её учебном периоде."""
        closed = exists().where(
            Statement.offering_id == offering.id,
            Statement.period_id == offering.period_id,
            or_(Statement.closed_at.is_not(None), Statement.status.in_(("closed", "signed"))),
        )
        return bool(await self._session.scalar(select(closed)))

    async def upsert_grades(self, offering_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError("T8.2")
