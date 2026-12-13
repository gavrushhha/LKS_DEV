"""Зависимости ведомостей из общей точки сборки приложения."""

from typing import Annotated, cast

from fastapi import Depends, Request

from app.core.access_deps import AccessClientDep
from app.core.errors import ApiError
from app.core.lks_db import LksSessionDep
from app.integrations.statement_contracts import (
    StatementFiles,
    StatementPolicy,
    StatementRating,
    StatementSource,
)
from app.repositories.statement_repository import StatementRepository
from app.services.statement_service import StatementService


async def get_statement_service(
    request: Request, session: LksSessionDep, access: AccessClientDep
) -> StatementService:
    """Получить все адаптеры из lifespan и сессию общего пула."""
    for key in ("statement_source", "statement_policy", "statement_rating", "statement_files"):
        if not hasattr(request.app.state, key):
            raise ApiError(503, "statement_dependencies_unavailable", "Зависимости ведомостей не настроены")
    return StatementService(
        StatementRepository(session),
        access,
        cast(StatementSource, request.app.state.statement_source),
        cast(StatementPolicy, request.app.state.statement_policy),
        cast(StatementRating, request.app.state.statement_rating),
        cast(StatementFiles, request.app.state.statement_files),
    )


StatementServiceDep = Annotated[StatementService, Depends(get_statement_service)]
