"""Сценарии работы с журналом."""

from uuid import UUID

from app.core.deps import User
from app.core.journal_access import journal_read_scope
from app.repositories.journal_repository import JournalRepository
from app.schemas.common import PageMeta
from app.schemas.journal import OfferingList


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
