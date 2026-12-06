"""Зависимости ресурсной авторизации."""

from typing import Annotated, cast

from fastapi import Depends, Request

from app.core.errors import ApiError
from app.integrations.access import AccessClient


async def get_access_client(request: Request) -> AccessClient:
    """Получить общий клиент ресурсных прав из жизненного цикла приложения."""
    client = getattr(request.app.state, "access_client", None)
    if client is None:
        raise ApiError(503, "access_unavailable", "Проверка прав недоступна")
    return cast(AccessClient, client)


AccessClientDep = Annotated[AccessClient, Depends(get_access_client)]
