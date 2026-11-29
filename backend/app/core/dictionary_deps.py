"""Получение общего сервиса справочников из жизненного цикла приложения."""

from typing import Annotated, cast

from fastapi import Depends, Request

from app.core.errors import ApiError
from app.services.dictionary_service import DictionaryService


async def get_dictionary_service(request: Request) -> DictionaryService:
    """Получить сервис, использующий общие подключения к БД и Redis."""
    service = getattr(request.app.state, "dictionary_service", None)
    if service is None:
        raise ApiError(503, "dictionary_source_unavailable", "Источник справочников не подключён")
    return cast(DictionaryService, service)


DictionaryServiceDep = Annotated[DictionaryService, Depends(get_dictionary_service)]
