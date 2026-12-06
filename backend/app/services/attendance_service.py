"""Валидация и сценарий массовой отметки посещаемости Т9.1."""

import json
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError

from app.core.deps import User
from app.core.errors import ApiError
from app.repositories.attendance_repository import AttendanceRepository
from app.schemas.attendance import AttendanceBulkItem, AttendanceBulkRequest
from app.schemas.journal import BulkError, BulkResult


class AttendanceService:
    """Обработка частичных ошибок до обращения к репозиторию."""

    def __init__(self, repository: AttendanceRepository) -> None:
        """Принять репозиторий посещаемости."""
        self._repository = repository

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
