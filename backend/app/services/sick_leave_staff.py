"""Чтение справок сотрудниками с разделением областей и медицинских полей."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Select, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.integrations.sick_leave_files import SickLeaveFiles
from app.integrations.sick_leave_recipients import SickLeaveStaffDirectory
from app.models.journal import JournalStudent, Lesson, Offering
from app.models.sick_leave import SickLeave, SickLeaveLesson
from app.repositories.teaching import teaches
from app.schemas.sick_leave import (
    SickLeaveResult,
    SickLeaveStaffBrief,
    SickLeaveStaffFull,
    SickLeaveStaffList,
)
from app.services.sick_leave_download import read_sick_leave_file


@dataclass(frozen=True)
class StaffScope:
    """Подтверждённые группы полной карточки и дисциплины ограниченного чтения."""

    groups: frozenset[str]
    offerings: frozenset[tuple[UUID, str]]
    actor: UUID


class SickLeaveStaffService:
    """Сотрудническая область без расширения прав из уведомлений и клиентских фильтров."""

    def __init__(
        self,
        session: AsyncSession,
        access: AccessClient,
        files: SickLeaveFiles,
        directory: SickLeaveStaffDirectory,
    ) -> None:
        """Принять сессию и заменяемые источники прав, назначений и файлов."""
        self.session, self.access, self.files, self.directory = session, access, files, directory

    async def _scope(self, user: User, group_id: str | None, *, download: bool = False) -> StaffScope:
        roles = set(user.roles)
        if not roles & ({"curator", "deanery"} if download else {"curator", "deanery", "teacher"}):
            raise ApiError(403, "insufficient_scope", "Нет прав на справки сотрудников")
        actor = grade_actor_id(user)
        groups: set[str] = set()
        actions = ("sick_leave_read", "sick_leave_download") if download else ("sick_leave_read",)
        if roles & {"curator", "deanery"}:
            assigned = await self.directory.groups_for(actor, user.roles)
            if group_id is not None:
                assigned &= {group_id}
            for group in sorted(assigned):
                allowed = True
                for action in actions:
                    if not await self.access.has_access(user.id, "group", group, action, fresh=True):
                        allowed = False
                if allowed:
                    groups.add(group)
        offerings: set[tuple[UUID, str]] = set()
        teaching_groups: set[str] = set()
        if "teacher" in roles and not download:
            query = select(Offering.id, Offering.group_id).where(teaches(actor))
            if group_id is not None:
                query = query.where(Offering.group_id == group_id)
            rows = (await self.session.execute(query)).all()
            for offering, group in rows:
                if await self.access.has_access(user.id, "group", group, "sick_leave_read", fresh=True) and (
                    await self.access.has_access(
                        user.id, "offering", str(offering), "sick_leave_read", fresh=True
                    )
                ):
                    offerings.add((offering, group))
                    teaching_groups.add(group)
        if group_id is not None:
            if group_id not in groups | teaching_groups:
                raise ApiError(403, "insufficient_scope", "Группа вне области ответственности")
        if not groups and not offerings:
            raise ApiError(403, "insufficient_scope", "Нет подтверждённой области справок")
        return StaffScope(frozenset(groups), frozenset(offerings), actor)

    @staticmethod
    def _query(scope: StaffScope) -> Select[SickLeave, str | None]:
        own_lessons = (
            select(1)
            .select_from(SickLeaveLesson)
            .join(
                Lesson,
                Lesson.id == SickLeaveLesson.lesson_id,
            )
            .join(Offering, Offering.id == Lesson.offering_id)
            .where(
                SickLeaveLesson.sick_leave_id == SickLeave.id,
                tuple_(Offering.id, Offering.group_id).in_(scope.offerings),
                teaches(scope.actor),
                Offering.group_id == JournalStudent.group_id,
                Lesson.date >= SickLeave.from_date,
                Lesson.date <= SickLeave.to_date,
            )
            .correlate(SickLeave, JournalStudent)
            .exists()
        )
        query = (
            select(SickLeave, JournalStudent.group_id)
            .join(
                JournalStudent,
                JournalStudent.id == SickLeave.student_id,
            )
            .where(
                SickLeave.status == "submitted", or_(JournalStudent.group_id.in_(scope.groups), own_lessons)
            )
        )
        return query

    async def _document(self, doc_id: UUID, scope: StaffScope) -> tuple[SickLeave, str]:
        row = (await self.session.execute(self._query(scope).where(SickLeave.id == doc_id))).one_or_none()
        if row is None:
            exists = await self.session.scalar(select(SickLeave.id).where(SickLeave.id == doc_id))
            if exists is None:
                raise ApiError(404, "sick_leave_not_found", "Справка не найдена")
            raise ApiError(403, "insufficient_scope", "Справка вне области ответственности")
        doc, group = row
        if group is None:
            raise ApiError(403, "insufficient_scope", "Группа студента не подтверждена")
        return doc, group

    async def _result(
        self, doc: SickLeave, group: str, scope: StaffScope
    ) -> SickLeaveStaffFull | SickLeaveStaffBrief:
        query = (
            select(SickLeaveLesson.lesson_id)
            .join(Lesson, Lesson.id == SickLeaveLesson.lesson_id)
            .where(
                SickLeaveLesson.sick_leave_id == doc.id,
                Lesson.date.between(doc.from_date, doc.to_date),
            )
        )
        if group not in scope.groups:
            query = query.join(Offering, Offering.id == Lesson.offering_id).where(
                tuple_(Offering.id, Offering.group_id).in_(scope.offerings),
                teaches(scope.actor),
                Offering.group_id == group,
            )
        lessons = list(await self.session.scalars(query.order_by(SickLeaveLesson.lesson_id)))
        if group in scope.groups:
            return SickLeaveStaffFull(**SickLeaveResult.model_validate(doc).model_dump(), lesson_ids=lessons)
        return SickLeaveStaffBrief(
            id=doc.id, from_date=doc.from_date, to_date=doc.to_date, status="submitted", lesson_ids=lessons
        )

    async def list(
        self,
        user: User,
        group_id: str | None,
        limit: int,
        cursor: UUID | None,
    ) -> SickLeaveStaffList:
        """Ограничить SQL-область до пагинации и вернуть допустимые поля каждой карточки."""
        scope = await self._scope(user, group_id)
        query = self._query(scope)
        if cursor is not None:
            query = query.where(SickLeave.id > cursor)
        rows = (await self.session.execute(query.order_by(SickLeave.id).limit(limit + 1))).all()
        items = [await self._result(doc, group, scope) for doc, group in rows[:limit] if group is not None]
        return SickLeaveStaffList(
            items=items, next_cursor=rows[limit - 1][0].id if len(rows) > limit else None
        )

    async def get(
        self, user: User, doc_id: UUID, group_id: str | None
    ) -> SickLeaveStaffFull | SickLeaveStaffBrief:
        """Прочитать только отправленную карточку из подтверждённой области сотрудника."""
        scope = await self._scope(user, group_id)
        doc, group = await self._document(doc_id, scope)
        return await self._result(doc, group, scope)

    async def download(self, user: User, doc_id: UUID, group_id: str | None) -> tuple[bytes, str]:
        """Проверить назначение и отдельный grant перед скачиванием с обязательным аудитом."""
        async with self.session.begin():
            scope = await self._scope(user, group_id, download=True)
            doc, _ = await self._document(doc_id, scope)
            result = await read_sick_leave_file(self.session, self.files, doc, grade_actor_id(user))
        return result
