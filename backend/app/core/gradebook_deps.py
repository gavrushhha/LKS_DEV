"""Зависимости API зачётки."""

from typing import Annotated

from fastapi import Depends

from app.core.access_deps import AccessClientDep
from app.core.lks_db import LksSessionDep
from app.repositories.gradebook_repository import GradebookRepository
from app.services.gradebook import GradebookService


async def get_gradebook_service(session: LksSessionDep, access: AccessClientDep) -> GradebookService:
    """Собрать сервис на общих БД и клиенте прав."""
    return GradebookService(GradebookRepository(session), access)


GradebookServiceDep = Annotated[GradebookService, Depends(get_gradebook_service)]
