"""Права, курсоры и публичное представление истории журнала."""

import base64
import binascii
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ValidationError

from app.core.deps import User
from app.core.errors import ApiError
from app.models.journal import AuditRecord
from app.repositories.journal_history import JournalHistoryRepository
from app.schemas.common import Ref
from app.schemas.journal_history import AuditRecord as AuditRecordResponse
from app.schemas.journal_history import HistoryAction, HistoryFilters
from app.services.journal_access import JournalAccess

_HISTORY_ROLES = frozenset({"teacher", "curator", "methodist", "admin"})
_ACTIONS: dict[str, HistoryAction] = {
    "create": "create",
    "created": "create",
    "update": "update",
    "updated": "update",
    "delete": "delete",
    "deleted": "delete",
}


class HistoryPosition(BaseModel):
    """Позиция страницы, связанная с дисциплиной и фильтрами запроса."""

    offering_id: UUID
    filters: str
    at: AwareDatetime
    id: UUID


@dataclass(frozen=True)
class HistoryPage:
    """Страница истории и необязательный курсор продолжения."""

    items: list[AuditRecordResponse]
    next_cursor: str | None


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _fingerprint(filters: HistoryFilters) -> str:
    payload = filters.model_dump(mode="json", exclude={"cursor", "limit"}, exclude_none=True)
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _decode_cursor(raw: str, offering_id: UUID, fingerprint: str) -> tuple[datetime, UUID]:
    try:
        payload = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        position = HistoryPosition.model_validate_json(payload)
        if position.offering_id != offering_id or position.filters != fingerprint:
            raise ValueError("Курсор относится к другому запросу")
    except (ValueError, ValidationError, binascii.Error) as exc:
        raise ApiError(400, "invalid_cursor", "Некорректный курсор истории") from exc
    return position.at, position.id


def _response(record: AuditRecord) -> AuditRecordResponse:
    action = _ACTIONS.get(record.action)
    if action is None:
        raise ApiError(503, "history_unavailable", "Запись истории содержит неизвестное действие")
    return AuditRecordResponse(
        id=record.id,
        entity=record.entity,
        entity_id=record.entity_id,
        action=action,
        actor=Ref(id=str(record.actor_id), name=str(record.actor_id)),
        before=record.before,
        after=record.after,
        created_at=_utc(record.created_at),
    )


class JournalHistoryService:
    """История дисциплины с ограничением преподавателя и групп куратора."""

    def __init__(self, repository: JournalHistoryRepository, access: JournalAccess) -> None:
        """Принять репозиторий истории и общую ресурсную авторизацию."""
        self._repository = repository
        self._access = access

    async def read(self, user: User, offering_id: UUID, filters: HistoryFilters) -> HistoryPage:
        """Получить разрешённую страницу и привести старый аудит к публичному контракту."""
        roles = tuple(role for role in user.roles if role in _HISTORY_ROLES)
        if not roles:
            raise ApiError(403, "insufficient_scope", "Нет прав на просмотр истории журнала")
        resource = await self._access.require(replace(user, roles=roles), offering_id, "read")
        if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
            raise ApiError(400, "invalid_period", "Дата начала позже даты окончания")
        fingerprint = _fingerprint(filters)
        position = _decode_cursor(filters.cursor, offering_id, fingerprint) if filters.cursor else None
        groups = None
        if not set(roles) & {"methodist", "admin"} and not (
            "teacher" in roles and resource.teacher_id is not None and user.id == str(resource.teacher_id)
        ):
            allowed = {resource.group_id}
            assigned = frozenset(user.schedule_group_ids) - allowed
            if assigned:
                historical = await self._repository.historical_groups(
                    offering_id, current_group=resource.group_id, assigned_groups=assigned
                )
                for group in historical:
                    if await self._access.can_read_group(user, group):
                        allowed.add(group)
            groups = frozenset(allowed)
        rows = await self._repository.page(
            offering_id, filters, current_group=resource.group_id, allowed_groups=groups, position=position
        )
        items = [_response(record) for record in rows[: filters.limit]]
        cursor = None
        if len(rows) > filters.limit:
            last = rows[filters.limit - 1]
            payload = (
                HistoryPosition(
                    offering_id=offering_id, filters=fingerprint, at=_utc(last.created_at), id=last.id
                )
                .model_dump_json()
                .encode()
            )
            cursor = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        return HistoryPage(items, cursor)
