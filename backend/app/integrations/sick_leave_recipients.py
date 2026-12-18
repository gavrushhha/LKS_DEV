"""Серверные групповые назначения адресатов до подключения общего справочника."""

from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.core.errors import ApiError


class GroupRecipients(BaseModel):
    """Явные назначения кураторов и сотрудников деканата на одну группу."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    curator_ids: tuple[UUID, ...]
    deanery_ids: tuple[UUID, ...]


class RecipientBindings(BaseModel):
    """Локальный формат назначений, не являющийся протоколом внешнего сервиса."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    groups: dict[str, GroupRecipients] = Field(min_length=1)

    @field_validator("groups")
    @classmethod
    def validate_groups(cls, value: dict[str, GroupRecipients]) -> dict[str, GroupRecipients]:
        """Отклонить пустые, неканонические и слишком длинные идентификаторы групп."""
        if any(not key or key != key.strip() or len(key) > 64 for key in value):
            raise ValueError("Нужны непустые идентификаторы групп без внешних пробелов, до 64 символов")
        return value


class SickLeaveRecipients(Protocol):
    """Заменяемый источник подтверждённых кураторов и деканата группы."""

    async def for_group(self, group_id: str) -> set[UUID]:
        """Получить назначения группы, не расширяя их до всего подразделения."""
        ...


class ConfiguredSickLeaveRecipients:
    """Назначения из проверенного серверного файла, без вымышленных адресатов."""

    def __init__(self, bindings: RecipientBindings) -> None:
        """Принять проверенные назначения администратора интеграций."""
        self._bindings = bindings

    @classmethod
    def from_file(cls, path: str) -> "ConfiguredSickLeaveRecipients":
        """Прочитать серверный файл без вывода его содержимого в ошибки и логи."""
        if not path:
            raise ApiError(503, "sick_leave_recipients_unavailable", "Не настроены назначения получателей")
        try:
            raw = Path(path).read_text(encoding="utf-8-sig")
            bindings = RecipientBindings.model_validate_json(raw)
        except (OSError, UnicodeError, ValidationError, ValueError):
            raise ApiError(
                503, "sick_leave_recipients_unavailable", "Не удалось прочитать назначения получателей"
            ) from None
        return cls(bindings)

    async def for_group(self, group_id: str) -> set[UUID]:
        """Вернуть только явные назначения указанной группы либо отложить рассылку."""
        group = self._bindings.groups.get(group_id)
        if group is None:
            raise ApiError(503, "sick_leave_group_unconfigured", "Для группы не настроены получатели")
        return set(group.curator_ids) | set(group.deanery_ids)

    async def groups_for(self, principal_id: UUID, roles: tuple[str, ...]) -> set[str]:
        """Получить группы только по самостоятельным назначениям подтверждённых ролей."""
        return {
            key
            for key, group in self._bindings.groups.items()
            if (
                ("curator" in roles and principal_id in group.curator_ids)
                or ("deanery" in roles and principal_id in group.deanery_ids)
            )
        }


class SickLeaveStaffDirectory(Protocol):
    """Граница источника действующих групповых назначений сотрудников."""

    async def groups_for(self, principal_id: UUID, roles: tuple[str, ...]) -> set[str]:
        """Проверить текущие назначения сотрудника на группы."""
        ...


class FileSickLeaveDirectory:
    """Актуальные назначения из серверного файла для чтения справок и уведомлений."""

    def __init__(self, path: str) -> None:
        """Сохранить путь, не читая файл для личных операций студента."""
        self._path = path

    async def for_group(self, group_id: str) -> set[UUID]:
        """Получить актуальных адресатов при каждой подготовке задания."""
        source = ConfiguredSickLeaveRecipients.from_file(self._path)
        return await source.for_group(group_id)

    async def groups_for(self, principal_id: UUID, roles: tuple[str, ...]) -> set[str]:
        """Перечитать назначения, чтобы отзыв доступа не требовал перезапуска API."""
        source = ConfiguredSickLeaveRecipients.from_file(self._path)
        return await source.groups_for(principal_id, roles)
