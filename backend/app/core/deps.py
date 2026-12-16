"""Зависимости FastAPI: текущий пользователь и проверка ролей."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings
from app.core.errors import ApiError
from app.integrations.identity import IdentityProvider
from app.source.tandem.client import TandemClient


@dataclass(frozen=True)
class User:
    """Текущий аутентифицированный пользователь и его роли."""

    id: str
    login: str
    roles: tuple[str, ...]
    schedule_group_ids: tuple[str, ...] = ()
    schedule_teacher_id: str | None = None
    schedule_child_ids: tuple[str, ...] = ()
    journal_child_group_ids: tuple[str, ...] = ()
    managed_group_ids: tuple[str, ...] = ()
    gradebook_group_ids: tuple[str, ...] = ()
    gradebook_offering_ids: tuple[UUID, ...] = ()
    managed_offering_ids: tuple[UUID, ...] = ()


def grade_actor_id(user: User) -> UUID:
    if settings.app_env == "dev" and (user.id, user.login, user.roles) == ("dev", "dev", ("methodist",)):
        return UUID(int=0)
    try:
        return UUID(user.id)
    except ValueError as exc:
        raise ApiError(
            503, "authentication_unavailable", "Идентификатор пользователя не подтверждён"
        ) from exc


_bearer = HTTPBearer(auto_error=False, scheme_name="bearerAuth")


async def get_identity_provider(request: Request) -> IdentityProvider | None:
    """Получить общий настроенный провайдер личности; отсутствие не даёт разрешения."""
    provider = getattr(request.app.state, "identity_provider", None)
    if provider is not None and not callable(getattr(provider, "authenticate", None)):
        raise ApiError(503, "authentication_unavailable", "Провайдер личности не настроен")
    return cast(IdentityProvider | None, provider)


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    provider: Annotated[IdentityProvider | None, Depends(get_identity_provider)],
) -> User:
    """Проверить пользователя общим identity либо явно включённой dev-заглушкой."""
    if credentials is None:
        raise ApiError(401, "unauthorized", "Требуется аутентификация")
    if provider is not None:
        try:
            user = await provider.authenticate(credentials.credentials)
        except (ConnectionError, TimeoutError) as exc:
            raise ApiError(503, "authentication_unavailable", "Аутентификация недоступна") from exc
        if not isinstance(user, User):
            raise ApiError(503, "authentication_unavailable", "Личность не подтверждена")
        return user
    if settings.app_env in {"stage", "prod"}:
        raise ApiError(503, "authentication_unavailable", "Аутентификация не настроена")
    stub = getattr(request.app.state, "access_stub", None)
    if stub is not None:
        from app.integrations.access_stub import StubAccessProvider

        if not isinstance(stub, StubAccessProvider):
            raise ApiError(503, "authentication_unavailable", "Аутентификация не настроена")
        return stub.authenticate(credentials.credentials)
    # TODO: разбор и валидация токена
    return User(id="dev", login="dev", roles=("methodist",))


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*allowed: str) -> Callable[[User], Awaitable[User]]:
    """Создать зависимость проверки наличия хотя бы одной разрешённой роли."""

    async def _dep(user: CurrentUser) -> User:
        if not set(allowed) & set(user.roles):
            raise ApiError(
                403,
                "insufficient_scope",
                "Недостаточно прав",
                detail=f"required: {', '.join(allowed)}",
            )
        return user

    return _dep


async def get_tandem_client(request: Request) -> TandemClient:
    """Получить общий клиент Тандема, подключив пул при первом обращении."""
    client = cast(TandemClient, request.app.state.tandem_client)
    await client.connect()
    return client
