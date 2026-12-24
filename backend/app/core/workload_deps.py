"""Ресурсная проверка чтения и экспорта учебной нагрузки."""

from dataclasses import dataclass
from typing import Annotated, Literal, Protocol

from fastapi import Depends

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser, User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.schemas.workload import WorkloadQuery

WorkloadOperation = Literal["read", "export"]


class WorkloadPolicy(Protocol):
    """Проверка всей запрошенной области, включая ставки и доплаты."""

    async def allows(
        self,
        access: AccessClient,
        user: User,
        query: WorkloadQuery,
        operation: WorkloadOperation,
        *,
        fresh: bool,
    ) -> bool:
        """Проверить роль, область и ресурсное право по матрице."""
        ...


def get_workload_policy() -> WorkloadPolicy:
    """Не выдавать доступ до определения обеих операций и полей в матрице прав."""
    raise ApiError(503, "access_unavailable", "Не настроена проверка области учебной нагрузки")


@dataclass(frozen=True)
class WorkloadAccess:
    """Контекст проверки текущего запроса."""

    user: User
    access: AccessClient
    policy: WorkloadPolicy

    async def require(
        self, query: WorkloadQuery, operation: WorkloadOperation, *, fresh: bool = False
    ) -> None:
        """Разрешить выдачу только при явном положительном решении."""
        allowed = await self.policy.allows(self.access, self.user, query, operation, fresh=fresh)
        if allowed is False:
            raise ApiError(403, "insufficient_scope", "Нет доступа к учебной нагрузке")
        if allowed is not True:
            raise ApiError(503, "access_unavailable", "Проверка прав недоступна")


def get_workload_access(
    user: CurrentUser,
    access: AccessClientDep,
    policy: Annotated[WorkloadPolicy, Depends(get_workload_policy)],
) -> WorkloadAccess:
    """Связать серверную личность и общий клиент проверки прав."""
    return WorkloadAccess(user, access, policy)


WorkloadAccessDep = Annotated[WorkloadAccess, Depends(get_workload_access)]
