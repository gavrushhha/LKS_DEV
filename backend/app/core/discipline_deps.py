"""Зависимости поиска дисциплин в локальной БД Т2."""

from typing import Annotated

from fastapi import Depends

from app.core.lks_db import DictionarySessionDep
from app.repositories.discipline_repository import DisciplineRepository
from app.services.discipline_service import DisciplineService


async def get_discipline_service(session: DictionarySessionDep) -> DisciplineService:
    """Собрать сервис поиска с read-only сессией общего пула."""
    return DisciplineService(DisciplineRepository(session))


DisciplineServiceDep = Annotated[DisciplineService, Depends(get_discipline_service)]
