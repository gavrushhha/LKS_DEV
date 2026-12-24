"""Сборка зависимостей дисциплин без неявных разрешений по ролям журнала."""

import asyncio
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.deps import CurrentUser, User
from app.core.errors import ApiError
from app.core.lks_db import LksSessionDep
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider
from app.repositories.courses import CourseRepository
from app.services.course_policy import CoursePolicy
from app.services.courses import CourseService

_bearer = HTTPBearer(auto_error=False, scheme_name="bearerAuth")


@dataclass(frozen=True)
class CourseIdentity:
    """Согласованная пара личности и провайдера прав дисциплин."""

    user: User
    local_access: AccessClient | None = None


def _load_stub(path: str) -> StubAccessProvider:
    try:
        return StubAccessProvider.from_file(path, environment=settings.app_env)
    except (OSError, ValueError):
        raise ApiError(503, "access_unavailable", "Политика дисциплин недоступна") from None


@dataclass(frozen=True)
class CourseStubAccess:
    """Проверка неизменности закрытой dev-политики без общего кэша решений."""

    path: str
    namespace: str

    async def has_access(self, user_id: str, resource: str, resource_id: str, action: str) -> bool:
        """Отказать при смене полномочий после аутентификации, в том числе во время работы с S3."""
        current = await asyncio.to_thread(_load_stub, self.path)
        return current.namespace == self.namespace and await current.has_access(
            user_id, resource, resource_id, action
        )


def get_course_identity(
    request: Request,
    user: CurrentUser,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> CourseIdentity:
    """Выбрать общий путь или отдельную политику разработки только для дисциплин."""
    path = settings.courses_access_stub_policy_file
    if not path:
        return CourseIdentity(user)
    if (
        settings.app_env != "dev"
        or settings.access_stub_policy_file
        or getattr(request.app.state, "identity_provider", None) is not None
        or getattr(request.app.state, "access_stub", None) is not None
        or settings.identity_jwks_url
        or settings.access_base_url
    ):
        raise ApiError(503, "access_unavailable", "Конфликт провайдеров доступа")
    if credentials is None:
        raise ApiError(401, "unauthorized", "Требуется аутентификация")
    stub = _load_stub(path)
    return CourseIdentity(
        stub.authenticate(credentials.credentials), AccessClient(CourseStubAccess(path, stub.namespace))
    )


CourseIdentityDep = Annotated[CourseIdentity, Depends(get_course_identity)]


def get_course_policy(
    identity: CourseIdentityDep, access: AccessClientDep, session: LksSessionDep
) -> CoursePolicy:
    """Использовать провайдер текущей личности и ту же транзакцию, что и публикация."""
    return CoursePolicy(CourseRepository(session), identity.local_access or access)


def get_course_service(
    request: Request,
    identity: CourseIdentityDep,
    policy: Annotated[CoursePolicy, Depends(get_course_policy)],
    session: LksSessionDep,
) -> CourseService:
    """Собрать сервис для аутентифицированного пользователя."""
    return CourseService(
        identity.user, policy, CourseRepository(session), getattr(request.app.state, "course_files", None)
    )


CourseServiceDep = Annotated[CourseService, Depends(get_course_service)]
