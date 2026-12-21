"""Общая авторизация чтения сводки и связанных шкал."""

from dataclasses import replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.models.journal import Offering
from app.repositories.journal_read_scope import JournalReadScope


def journal_read_scope(user: User) -> JournalReadScope:
    """Собрать объединение областей только из доверенного контекста личности."""
    roles = set(user.roles)
    if roles & {"methodist", "admin"}:
        return JournalReadScope(unrestricted=True)
    if not roles & {"student", "parent", "teacher", "curator"}:
        raise ApiError(403, "insufficient_scope", "Нет прав на чтение учебных данных")
    try:
        teacher_id = UUID(user.id) if "teacher" in roles else None
        students = {UUID(user.id)} if "student" in roles else set()
        if "parent" in roles:
            students.update(UUID(identifier) for identifier in user.schedule_child_ids)
    except ValueError as exc:
        raise ApiError(503, "authentication_unavailable", "Учебная область личности не подтверждена") from exc
    groups = frozenset(user.schedule_group_ids) if "curator" in roles else frozenset()
    if not (teacher_id or students or groups):
        raise ApiError(403, "insufficient_scope", "Нет подтверждённой учебной области")
    return JournalReadScope(teacher_id=teacher_id, group_ids=groups, student_ids=frozenset(students))


class JournalReadAccess:
    """Учебные связи с обязательными решениями access по дисциплине и группе."""

    def __init__(self, session: AsyncSession, access: AccessClient) -> None:
        """Принять общий пул сессий и заменяемый клиент решений."""
        self._session = session
        self._access = access

    async def authorize(
        self, user: User, offering_id: UUID | None = None, *, fresh: bool = False
    ) -> JournalReadScope:
        """Подтвердить область до чтения строк студентов и содержимого шкал."""
        scope = journal_read_scope(user)
        query = select(Offering.id, Offering.group_id).where(scope.offering_predicate())
        if offering_id is not None:
            query = query.where(Offering.id == offering_id)
        rows = (await self._session.execute(query)).all()
        allowed = set()
        groups = set()
        for row in rows:
            if not await self._access.has_access(user.id, "offering", str(row.id), "read", fresh=fresh):
                continue
            if await self._access.has_access(user.id, "group", row.group_id, "read", fresh=fresh):
                allowed.add(row.id)
                groups.add((row.id, row.group_id))
        if offering_id is not None and offering_id not in allowed:
            raise ApiError(403, "insufficient_scope", "Нет доступа к сводке дисциплины")
        return replace(scope, offering_ids=frozenset(allowed), offering_groups=frozenset(groups))
