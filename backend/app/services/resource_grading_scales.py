"""Ресурсное чтение шкал отдельно от справочного каталога."""

from uuid import UUID

from app.core.deps import User
from app.integrations.access import AccessClient
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.schemas.dictionaries import GradingScale
from app.services.journal_read_access import JournalReadAccess, journal_read_scope


class ResourceGradingScaleService:
    """Связанные шаблоны с SQL-областью и обязательной ресурсной проверкой."""

    def __init__(
        self, repository: GradingScaleRepository, scope_access: JournalReadAccess, access: AccessClient
    ) -> None:
        """Принять хранилище шкал и серверные источники прав."""
        self._repository = repository
        self._scope_access = scope_access
        self._access = access

    async def read(
        self, user: User, *, offering_id: UUID | None = None, scale_id: UUID | None = None
    ) -> list[GradingScale]:
        """Пересечь клиентские фильтры с учебными связями и решениями access."""
        scope = journal_read_scope(user)
        if not scope.unrestricted or offering_id is not None:
            scope = await self._scope_access.authorize(user, offering_id)
        candidates = await self._repository.resource_ids(scope, offering_id=offering_id, scale_id=scale_id)
        allowed = set()
        for identifier in candidates:
            if await self._access.has_access(user.id, "grading_scale", str(identifier), "read"):
                allowed.add(identifier)
        return await self._repository.list_authorized(frozenset(allowed))
