"""Зависимости сервиса журнала."""

from typing import Annotated

from fastapi import Depends

from app.core.lks_db import LksSessionDep
from app.repositories.journal_repository import JournalRepository
from app.services.journal_service import JournalService


async def get_journal_service(session: LksSessionDep) -> JournalService:
    """Создать сервис с сессией общего пула ЛКС."""
    return JournalService(JournalRepository(session))


JournalServiceDep = Annotated[JournalService, Depends(get_journal_service)]
