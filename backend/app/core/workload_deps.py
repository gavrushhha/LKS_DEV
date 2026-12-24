"""Ресурсные права на часы, экспорт и кадровые сведения преподавателя."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser, User, get_current_user, get_identity_provider
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.integrations.identity import IdentityProvider
from app.repositories.workload import WorkloadOffering, workload_scope
from app.schemas.workload import WorkloadFilter, WorkloadQuery

WorkloadOperation = Literal["read", "export"]
_bearer = HTTPBearer(auto_error=False, scheme_name="bearerAuth")


def _denied() -> ApiError:
    return ApiError(403, "insufficient_scope", "Нет доступа к учебной нагрузке")


@dataclass(frozen=True)
class WorkloadGrant:
    """Проверенная целиком область одного ответа."""

    offerings: tuple[WorkloadOffering, ...]
    pay: bool


@dataclass(frozen=True)
class WorkloadAccess:
    """Проверка области по субъекту, актуальным назначениям и решениям Access."""

    user: User
    access: AccessClient
    authenticate: Callable[[], Awaitable[User]]

    def _actor(self) -> UUID:
        try:
            actor = UUID(self.user.id)
            if not actor.int:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise ApiError(503, "authentication_unavailable", "Личность не подтверждена") from exc
        return actor

    def resolve(self, params: WorkloadFilter) -> WorkloadQuery:
        """Подставить подтверждённого преподавателя для запроса собственной нагрузки."""
        if params.teacher_id is None and "teacher" not in self.user.roles:
            raise _denied()
        return WorkloadQuery(
            teacher_id=params.teacher_id or self._actor(),
            period_id=params.period_id,
            offering_id=params.offering_id,
            date_from=params.date_from,
            date_to=params.date_to,
        )

    async def require(
        self,
        session: AsyncSession,
        query: WorkloadQuery,
        operation: WorkloadOperation,
        *,
        previous: WorkloadGrant | None = None,
    ) -> WorkloadGrant:
        """Проверить каждое назначение, не выдавая частичный итог или устаревший файл."""
        user = self.user if previous is None else await self.authenticate()
        if user.id != self.user.id:
            raise _denied()
        actor = self._actor()
        owner = "teacher" in user.roles and actor == query.teacher_id
        manager = bool({"methodist", "admin"}.intersection(user.roles))
        groups = set(user.managed_group_ids) if manager else set()
        offerings = set(user.managed_offering_ids) if manager else set()
        if not (owner or groups or offerings):
            raise _denied()

        selected = await workload_scope(session, query)
        if not selected or not all(
            owner or row.group_id in groups or row.id in offerings for row in selected
        ):
            raise _denied()
        action = f"workload_{operation}"
        for group in dict.fromkeys(row.group_id for row in selected):
            if not await self.access.has_access(self.user.id, "group", group, action, fresh=True):
                raise _denied()
        for row in selected:
            if not await self.access.has_access(self.user.id, "offering", str(row.id), action, fresh=True):
                raise _denied()
        pay = owner and await self.access.has_access(
            self.user.id, "teacher", str(actor), f"workload_pay_{operation}", fresh=True
        )
        grant = WorkloadGrant(selected, pay)
        if previous is not None:
            # За время формирования XLSX или ожидания Access могли снять и снова выдать назначение.
            if previous != grant or await workload_scope(session, query) != selected:
                raise _denied()
        return grant


def get_workload_access(
    request: Request,
    user: CurrentUser,
    access: AccessClientDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    provider: Annotated[IdentityProvider | None, Depends(get_identity_provider)],
) -> WorkloadAccess:
    """Связать подтверждённую серверную личность с общим клиентом проверки прав."""

    async def authenticate() -> User:
        # Повторное получение CurrentUser через Depends вернуло бы кэш первого допуска.
        try:
            return await get_current_user(request, credentials, provider)
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(503, "authentication_unavailable", "Проверка личности недоступна") from exc

    return WorkloadAccess(user, access, authenticate)


WorkloadAccessDep = Annotated[WorkloadAccess, Depends(get_workload_access)]
