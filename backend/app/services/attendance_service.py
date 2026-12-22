"""Авторизация и валидация массовой отметки посещаемости."""

import asyncio
import json
from hashlib import sha256
from uuid import UUID

from httpx import HTTPError
from pydantic import ValidationError

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.integrations.access import AccessClient
from app.repositories.attendance_repository import AttendanceRepository
from app.schemas.attendance import AttendanceBulkItem, AttendanceBulkRequest, AttendanceRespectfulResult
from app.schemas.journal import BulkError, BulkResult
from app.services.journal_access import JournalAccess

logger = get_logger(__name__)


class AttendanceService:
    """Обработка частичных ошибок до обращения к репозиторию."""

    def __init__(
        self, repository: AttendanceRepository, access: AccessClient, authorizer: JournalAccess | None = None
    ) -> None:
        """Принять репозиторий посещаемости и клиент ресурсной авторизации."""
        self._repository = repository
        self._access = access
        self._authorizer = authorizer

    async def _require_write(self, offering_id: UUID, user: User) -> UUID:
        if not set(user.roles) & {"teacher", "methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет прав на отметку посещаемости")
        actor_id = grade_actor_id(user)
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
        if self._authorizer is not None:
            await self._authorizer.require(user, offering_id, "write", missing_code="offering_not_found")
        return actor_id

    async def mark_respectful(
        self,
        offering_id: UUID,
        attendance_id: UUID,
        sick_leave_id: UUID,
        user: User,
    ) -> AttendanceRespectfulResult:
        """Подтвердить уважительность по справке с действующими правами записи журнала."""
        if not set(user.roles) & {"teacher", "methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет прав на отметку посещаемости")
        # Репозиторий проверяет роль, обе области и свежие права под блокировкой дисциплины.
        actor_id = grade_actor_id(user)
        return await self._repository.mark_respectful(
            offering_id,
            attendance_id,
            sick_leave_id,
            actor_id,
            user.roles,
        )

    async def bulk_upsert(
        self,
        offering_id: UUID,
        user: User,
        key: UUID,
        request: AttendanceBulkRequest,
    ) -> BulkResult:
        """Проверить автора и строки запроса, затем сохранить результат одной транзакцией."""
        actor_id = await self._require_write(offering_id, user)
        payload = json.dumps(
            request.model_dump(
                mode="json", warnings=False, exclude={"reason"} if request.reason is None else set()
            ),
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
            request.reason,
        )
