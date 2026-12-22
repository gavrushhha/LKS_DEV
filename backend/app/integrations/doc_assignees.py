"""Серверные назначения согласующих по роли для документов владельца."""

import asyncio
import json
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from app.core.config import settings
from app.core.errors import ApiError


class AssigneeBindings(BaseModel):
    """Проверяемая локальная карта владельцев, ролей и назначенных сотрудников."""

    model_config = ConfigDict(extra="forbid")
    owners: dict[UUID, dict[str, list[UUID]]]

    @field_validator("owners", mode="before")
    @classmethod
    def unique_owners(cls, value: Any) -> Any:
        """Не разрешать несколько записей одного UUID в различном представлении."""
        if isinstance(value, dict) and len({UUID(str(key)) for key in value}) != len(value):
            raise ValueError("Неоднозначные UUID владельцев")
        return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющийся ключ назначений")
        result[key] = value
    return result


class DocAssignees(Protocol):
    """Граница источника назначений согласующих."""

    async def resolve(self, owner: UUID, roles: set[str]) -> dict[str, UUID]:
        """Однозначно разрешить все нужные роли владельца за одно чтение."""
        ...


class FileDocAssignees:
    """Актуальные назначения из серверного файла с проверкой однозначности."""

    def __init__(self, path: str) -> None:
        """Сохранить путь без чтения конфигурации для маршрутов по UUID."""
        self.path = path

    async def resolve(self, owner: UUID, roles: set[str]) -> dict[str, UUID]:
        """Прочитать файл один раз и потребовать одного согласующего на каждую роль."""
        if not roles:
            return {}
        try:
            content = await asyncio.to_thread(Path(self.path).read_text, encoding="utf-8-sig")
            bindings = AssigneeBindings.model_validate(json.loads(content, object_pairs_hook=_unique_object))
        except (OSError, UnicodeError, ValidationError, ValueError):
            raise ApiError(503, "doc_assignees_unavailable", "Не настроены назначения согласующих") from None
        assigned = bindings.owners.get(owner, {})
        result = {}
        for role in roles:
            users = set(assigned.get(role, []))
            if len(users) != 1:
                raise ApiError(503, "doc_assignee_unresolved", "Нет однозначного согласующего для роли")
            result[role] = users.pop()
        return result


def get_doc_assignees() -> DocAssignees:
    """Получить заменяемый источник серверных назначений."""
    return FileDocAssignees(settings.teacher_docs_assignees_file)
