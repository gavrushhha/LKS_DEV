"""Авторизация и валидация массовой отметки посещаемости."""

import asyncio
import json
from hashlib import sha256
from uuid import UUID

from httpx import HTTPError
from pydantic import ValidationError

from app.core.deps import User
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.integrations.access import AccessClient
from app.repositories.attendance_repository import AttendanceRepository
from app.schemas.attendance import AttendanceBulkItem, AttendanceBulkRequest
from app.schemas.journal import BulkError, BulkResult

logger = get_logger(__name__)


class AttendanceService:
    """Обработка частичных ошибок до обращения к репозиторию."""

    def __init__(self, repository: AttendanceRepository, access: AccessClient) -> None:
        """Принять репозиторий посещаемости и клиент ресурсной авторизации."""
        self._repository = repository
        self._access = access

    async def bulk_upsert(
        self,
        offering_id: UUID,
        user: User,
        key: UUID,
        request: AttendanceBulkRequest,
    ) -> BulkResult:
        """Проверить автора и строки запроса, затем сохранить результат одной транзакцией."""
        if not set(user.roles) & {"teacher", "methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет прав на отметку посещаемости")
        try:
            actor_id = UUID(user.id)
        except ValueError as exc:
            raise ApiError(
                503, "authentication_unavailable", "Идентификатор пользователя не подтверждён"
            ) from exc
        # Проверять ресурс и при повторе: прежний ключ не продлевает отозванные права.
        try:
            async with asyncio.timeout(3):
                allowed = await self._access.has_access(user.id, "offering", str(offering_id), "write")
        except (NotImplementedError, TimeoutError, OSError, HTTPError) as exc:
            logger.warning("attendance_access_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "access_unavailable", "Проверка прав недоступна") from exc
        if allowed is False:
            raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")
        if allowed is not True:
            raise ApiError(503, "access_unavailable", "Не получено решение о доступе")
        payload = json.dumps(
            request.model_dump(mode="json", warnings=False),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        fingerprint = sha256(payload.encode("utf-8", errors="backslashreplace")).hexdigest()
        items: list[tuple[int, AttendanceBulkItem]] = []
        errors: list[BulkError] = []
        for index, raw in enumerate(request.items):
            try:
                item = AttendanceBulkItem.model_validate(raw)
            except ValidationError:
                errors.append(
                    BulkError(
                        index=index,
                        code="invalid_attendance",
                        message="Некорректный студент или статус посещаемости",
                    )
                )
            else:
                items.append((index, item))
        return await self._repository.bulk_upsert(
            offering_id,
            request.lesson_id,
            actor_id,
            user.roles,
            key,
            fingerprint,
            items,
            errors,
        )
