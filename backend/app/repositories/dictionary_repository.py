"""Получение справочников независимо от конкретного источника."""

from typing import Protocol

from app.schemas.dictionaries import DictionaryItem, DictionaryKind


class DictionarySource(Protocol):
    """Контракт источника полного справочника."""

    async def fetch(self, kind: DictionaryKind) -> list[DictionaryItem]:
        """Прочитать и преобразовать все записи справочника."""
        ...


class DictionaryRepository:
    """Доступ к справочникам независимо от способа хранения."""

    def __init__(self, source: DictionarySource) -> None:
        """Принять готовый источник через зависимости приложения."""
        self._source = source

    async def list_items(self, kind: DictionaryKind) -> list[DictionaryItem]:
        """Получить полный список из выбранного источника."""
        return await self._source.fetch(kind)
