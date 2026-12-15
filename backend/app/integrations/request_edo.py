"""Явная заглушка будущей интеграции заявок с ЭДО."""

from uuid import UUID

from app.core.errors import ApiError


def prepare_stub(request_id: UUID, *, enabled: bool) -> dict[str, str]:
    """Сообщить состояние заглушки без утверждения о реальной отправке."""
    if not enabled:
        raise ApiError(503, "request_edo_disabled", "Интеграция ЭДО отключена")
    return {"request_id": str(request_id), "status": "stub_not_sent"}
