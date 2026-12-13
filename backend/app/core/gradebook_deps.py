"""Зависимости API зачётки."""

from typing import Annotated, cast

from fastapi import Depends, Request
from redis.asyncio import Redis

from app.core.access_deps import AccessClientDep
from app.core.lks_db import LksSessionDep
from app.core.program_progress_cache import ProgramProgressCache
from app.repositories.gradebook_repository import GradebookRepository
from app.services.gradebook import GradebookService


async def get_gradebook_service(
    request: Request, session: LksSessionDep, access: AccessClientDep
) -> GradebookService:
    """Собрать сервис на общих БД и клиенте прав."""
    redis = cast(Redis | None, getattr(request.app.state, "redis", None))
    cache = ProgramProgressCache(redis) if redis is not None else None
    return GradebookService(GradebookRepository(session), access, cache)


GradebookServiceDep = Annotated[GradebookService, Depends(get_gradebook_service)]
