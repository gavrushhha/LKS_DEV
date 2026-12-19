"""Закрытая выдача показателей служебной учётной записи мониторинга."""

from typing import Annotated

from fastapi import APIRouter, Depends
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.responses import Response

from app.core.deps import User, get_identity_provider, require_roles
from app.core.errors import ApiError
from app.core.http_metrics import registry
from app.integrations.identity import IdentityProvider

router = APIRouter(tags=["System"])


@router.get("/metrics", include_in_schema=False)
async def metrics(
    _user: Annotated[User, Depends(require_roles("monitoring"))],
    provider: Annotated[IdentityProvider | None, Depends(get_identity_provider)],
) -> Response:
    """Выдать показатели только подтверждённой служебной роли мониторинга."""
    if provider is None:
        raise ApiError(503, "authentication_unavailable", "Провайдер личности не настроен")
    return Response(
        content=generate_latest(registry),
        headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
    )
