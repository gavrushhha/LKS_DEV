"""Проверки дисциплины, группы и области студентов журнала."""

from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.models.journal import Grade, JournalStudent, Lesson, Offering
from app.repositories.journal_repository import OfferingReadScope
from app.repositories.teaching import active_assignment, assignment_is_active


@dataclass(frozen=True)
class JournalResource:
    """Серверная принадлежность дисциплины преподавателю и группе."""

    id: UUID
    teacher_id: UUID | None
    group_id: str


class JournalAccess:
    """Ресурсная авторизация независимо от клиентских фильтров."""

    def __init__(self, session: AsyncSession, access: AccessClient) -> None:
        """Принять сессию общего пула и клиент прав."""
        self._session = session
        self._access = access

    async def require(
        self,
        user: User,
        resource_id: UUID,
        action: Literal["read", "write"],
        *,
        kind: Literal["offering", "lesson", "grade"] = "offering",
        missing_code: str = "not_found",
    ) -> JournalResource:
        """Проверить роль и получить дисциплину по серверной связи ресурса."""
        roles = set(user.roles)
        allowed_roles = {"teacher", "methodist", "admin"}
        if action == "read":
            allowed_roles |= {"student", "parent", "curator"}
        if not roles & allowed_roles:
            raise ApiError(403, "insufficient_scope", "Нет прав на операцию журнала")
        if action == "write":
            grade_actor_id(user)
        teacher_id = (
            Offering.teacher_id
            if action == "write"
            else case((active_assignment(), Offering.teacher_id)).label("teacher_id")
        )
        query = select(Offering.id, teacher_id, Offering.group_id)
        if kind == "lesson":
            query = query.join(Lesson, Lesson.offering_id == Offering.id).where(Lesson.id == resource_id)
        elif kind == "grade":
            query = query.join(Grade, Grade.offering_id == Offering.id).where(
                Grade.id == resource_id, Grade.deleted_at.is_(None)
            )
        else:
            query = query.where(Offering.id == resource_id)
        if action == "write":
            query = query.with_for_update(of=Offering)

        async def load_resource() -> JournalResource:
            row = (await self._session.execute(query)).one_or_none()
            if row is None:
                raise ApiError(404, missing_code, "Ресурс журнала не найден")
            # Снимок SELECT FOR UPDATE предшествует ожиданию импорта. Для записи
            # читаем проекцию заново, пока блокировка Offering ещё удерживается.
            if action == "write" and not await assignment_is_active(self._session, row.id):
                return JournalResource(row.id, None, row.group_id)
            return JournalResource(row.id, row.teacher_id, row.group_id)

        if self._session.in_transaction():
            resource = await load_resource()
        else:
            async with self._session.begin():
                resource = await load_resource()
        await self.require_resource(user, resource, action)
        return resource

    async def require_resource(
        self, user: User, resource: JournalResource, action: Literal["read", "write"]
    ) -> None:
        """Проверить одновременно область пользователя и решения по дисциплине и группе."""
        roles = set(user.roles)
        privileged = bool(roles & {"methodist", "admin"})
        own = "teacher" in roles and resource.teacher_id is not None and user.id == str(resource.teacher_id)
        groups = set(user.schedule_group_ids) if roles & {"student", "curator"} else set()
        if "parent" in roles and user.schedule_child_ids:
            groups.update(user.journal_child_group_ids)
        if action == "read" and not privileged and not own and resource.group_id not in groups:
            identifiers = {user.id} if "student" in roles else set()
            if "parent" in roles:
                identifiers.update(user.schedule_child_ids)
            student_ids = []
            for identifier in identifiers:
                try:
                    student_ids.append(UUID(identifier))
                except ValueError:
                    continue
            if student_ids:
                member = await self._session.scalar(
                    select(JournalStudent.id)
                    .where(JournalStudent.id.in_(student_ids), JournalStudent.group_id == resource.group_id)
                    .limit(1)
                )
                if member is not None:
                    groups.add(resource.group_id)
        if not privileged and not own and (action == "write" or resource.group_id not in groups):
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")
        for kind, identifier in (("offering", str(resource.id)), ("group", resource.group_id)):
            if not await self._access.has_access(user.id, kind, identifier, action):
                raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине или группе")

    async def can_read_group(self, user: User, group_id: str) -> bool:
        """Проверить отдельное разрешение на чтение указанной группы."""
        return await self._access.has_access(user.id, "group", group_id, "read")

    async def read_scope(
        self,
        user: User,
        scope: OfferingReadScope,
        *,
        group_id: str | None = None,
        teacher_id: UUID | None = None,
        period_id: UUID | None = None,
    ) -> OfferingReadScope:
        """Проверить права на кандидатов фильтра до подсчёта и пагинации."""
        query = select(Offering.id, Offering.teacher_id, Offering.group_id).where(
            scope.predicate(group_id=group_id, teacher_id=teacher_id, period_id=period_id)
        )
        if self._session.in_transaction():
            rows = (await self._session.execute(query)).all()
        else:
            async with self._session.begin():
                rows = (await self._session.execute(query)).all()
        allowed = set()
        for row in rows:
            try:
                await self.require_resource(
                    user, JournalResource(row.id, row.teacher_id, row.group_id), "read"
                )
            except ApiError as exc:
                if exc.status_code != 403:
                    raise
            else:
                allowed.add(row.id)
        return replace(scope, offering_ids=frozenset(allowed))
