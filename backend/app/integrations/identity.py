"""Заменяемая граница проверки пользовательского JWT доверенным identity-провайдером."""

from typing import TYPE_CHECKING, Protocol

from app.core.config import settings

if TYPE_CHECKING:
    from app.core.deps import User


class IdentityProvider(Protocol):
    """Провайдер подтверждённой личности без заданного внешнего SSO-протокола."""

    async def authenticate(self, token: str) -> "User":
        """Проверить подпись, срок и серверные роли либо отклонить токен."""
        ...


class IdentityClient:
    """Прежняя заготовка транспорта JWKS до согласованного подключения платформы."""

    def __init__(self) -> None:
        """Подготовить место для кэша ключей без неявного доверия токенам."""
        self._jwks: dict[str, object] | None = None

    async def verify_token(self, token: str) -> dict[str, object]:
        """Сохранить явную неготовность прежнего транспорта вместо непроверенных claims."""
        if not settings.identity_jwks_url:
            raise RuntimeError("IDENTITY_JWKS_URL не задан")
        raise NotImplementedError("Проверка JWT платформы не подключена")
