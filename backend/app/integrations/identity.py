"""Клиент identity: проверка JWT по JWKS (T10.1)."""

from app.core.config import settings
from app.integrations.http import ExternalHttpClient, ExternalServiceUnavailable


class IdentityClient:
    def __init__(self, http: ExternalHttpClient | None = None) -> None:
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
        """TODO(T10.1): получить JWKS, проверить подпись и срок, вернуть claims."""
        if not settings.identity_jwks_url:
            raise RuntimeError("IDENTITY_JWKS_URL не задан")
        raise NotImplementedError("T10.1")
