"""Сценарии чтения журнала и правила доступа."""

from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.repositories.journal_repository import JournalRepository, OfferingReadScope
from app.schemas.common import PageMeta
from app.schemas.journal import OfferingList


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

    teacher_id = None
    if "teacher" in roles:
        try:
            teacher_id = UUID(user.id)
        except ValueError:
            pass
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
