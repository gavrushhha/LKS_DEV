"""Клиент сервиса access: проверка прав на ресурс (T10.1)."""

from app.core.config import settings
from app.core.errors import ApiError


class AccessClient:
    async def has_access(self, user_id: str, resource: str, resource_id: str, action: str) -> bool:
        """TODO(T10.1): HTTP-вызов access с кэшем в Redis (TTL 60 с)."""
        if not settings.access_base_url:
            # Локальный методист может отмечать посещаемость открытой дисциплины.
            # Существование дисциплины и занятия и состояние ведомости проверяются в транзакции.
            if settings.app_env == "dev" and (user_id, resource, action) == ("dev", "offering", "write"):
                return True
            raise ApiError(503, "access_unavailable", "Сервис прав недоступен")
        raise NotImplementedError("T10.1")
