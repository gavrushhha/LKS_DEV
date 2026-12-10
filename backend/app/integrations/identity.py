"""Заменяемая граница проверки пользовательского JWT доверенным identity-провайдером."""

from typing import TYPE_CHECKING, Protocol

from app.core.config import settings
from app.integrations.http import ExternalHttpClient, ExternalServiceUnavailable

if TYPE_CHECKING:
    from app.core.deps import User


class IdentityProvider(Protocol):
    """Провайдер подтверждённой личности без заданного внешнего SSO-протокола."""

    async def authenticate(self, token: str) -> "User":
        """Проверить подпись, срок и серверные роли либо отклонить токен."""
        ...


class IdentityClient:
    """Прежняя заготовка транспорта JWKS до согласованного подключения платформы."""

    def __init__(self, http: ExternalHttpClient | None = None) -> None:
        """Подготовить место для кэша ключей без неявного доверия токенам."""
        self._http = http
        self._jwks: dict[str, object] | None = None

    async def fetch_jwks(self) -> dict[str, object]:
        """Получить публичные ключи; проверка токена остаётся отдельной задачей."""
        if self._http is None or not settings.identity_jwks_url:
            raise ExternalServiceUnavailable("identity is not configured")
        response = await self._http.get(settings.identity_jwks_url)
        if response.status_code != 200:
            raise ExternalServiceUnavailable("identity keys unavailable")
        try:
            keys = response.json()
        except ValueError as exc:
            raise ExternalServiceUnavailable("invalid identity keys") from exc
        if not isinstance(keys, dict) or not isinstance(keys.get("keys"), list):
            raise ExternalServiceUnavailable("invalid identity keys")
        return keys

    async def verify_token(self, token: str) -> dict[str, object]:
        """Сохранить явную неготовность прежнего транспорта вместо непроверенных claims."""
        if not settings.identity_jwks_url:
            raise RuntimeError("IDENTITY_JWKS_URL не задан")
        raise NotImplementedError("Проверка JWT платформы не подключена")
