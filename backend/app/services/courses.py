"""Список дисциплин и публикация учебных документов."""

import asyncio
from collections.abc import AsyncIterable
from hashlib import sha256
from typing import Literal, Protocol
from uuid import UUID, uuid4

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.course_files import CourseFiles
from app.repositories.courses import CourseRepository
from app.schemas.courses import Course, DocumentKind, VersionInfo
from app.services.student_requests import validate_pdf

type CourseAction = Literal["list", "history", "download", "upload"]


class CoursePolicy(Protocol):
    """Серверное решение по точной операции с учётом ролей, полей, области и access."""

    async def scope(
        self,
        user: User,
        action: CourseAction,
        kind: DocumentKind | None = None,
        version: int | None = None,
        *,
        fresh: bool = False,
    ) -> frozenset[UUID]:
        """Получить доступные UUID с актуальной проверкой для выдачи файла или публикации."""
        ...


class CourseService:
    """Операции над дисциплинами в доверенной области текущего пользователя."""

    def __init__(
        self, user: User, policy: CoursePolicy, repository: CourseRepository, files: CourseFiles | None
    ) -> None:
        """Принять пользователя и инфраструктуру из зависимостей приложения."""
        self._user = user
        self._policy = policy
        self._repository = repository
        self._files = files

    def _storage(self) -> CourseFiles:
        if self._files is None:
            raise ApiError(503, "course_files_unavailable", "Хранилище дисциплин не настроено")
        return self._files

    async def _authorize(
        self, action: CourseAction, kind: DocumentKind, offering_id: UUID, version: int | None = None
    ) -> None:
        allowed = await self._policy.scope(
            self._user, action, kind, version, fresh=action in {"upload", "download"}
        )
        if offering_id not in allowed:
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине")

    async def courses(
        self, period_id: UUID | None, group_id: str | None, teacher_id: UUID | None, limit: int, offset: int
    ) -> list[Course]:
        """Получить список закреплений по разрешённым идентификаторам."""
        scope = await self._policy.scope(self._user, "list")
        return await self._repository.courses(scope, period_id, group_id, teacher_id, limit, offset)

    async def history(
        self, kind: DocumentKind, offering_id: UUID, limit: int, offset: int
    ) -> list[VersionInfo]:
        """Получить метаданные редакций без выдачи файлов."""
        await self._authorize("history", kind, offering_id)
        await self._repository.require(offering_id)
        return await self._repository.versions(kind, offering_id, limit=limit, offset=offset)

    async def download(
        self, kind: DocumentKind, offering_id: UUID, version: int | None
    ) -> tuple[VersionInfo, bytes]:
        """Получить выбранную либо последнюю редакцию с повторной проверкой перед выдачей."""
        await self._authorize("download", kind, offering_id, version)
        rows = await self._repository.versions(kind, offering_id, limit=1, version=version)
        if not rows:
            raise ApiError(404, "course_version_not_found", "Версия документа не найдена")
        info = rows[0]
        content = await self._storage().get(kind, info.id, info.size, info.sha256)
        await self._authorize("download", kind, offering_id, version)
        return info, content

    async def upload(
        self,
        kind: DocumentKind,
        offering_id: UUID,
        media_type: str,
        stream: AsyncIterable[bytes],
    ) -> VersionInfo:
        """Проверить PDF, записать объект и только затем опубликовать новую версию."""
        await self._authorize("upload", kind, offering_id)
        await self._repository.require(offering_id)
        try:
            actor = UUID(self._user.id)
        except ValueError as exc:
            raise ApiError(503, "authentication_unavailable", "Личность не подтверждена") from exc
        if media_type.split(";", 1)[0].strip().lower() != "application/pdf":
            raise ApiError(415, "invalid_media_type", "Ожидается файл PDF")
        buffer = bytearray()
        async for chunk in stream:
            if len(buffer) + len(chunk) > settings.courses_max_file_bytes:
                raise ApiError(413, "course_file_too_large", "Превышен допустимый размер PDF")
            buffer.extend(chunk)
        content = bytes(buffer)
        await asyncio.to_thread(validate_pdf, content)
        file_id = uuid4()
        await self._storage().put(kind, file_id, content)
        await self._authorize("upload", kind, offering_id)
        return await self._repository.append(
            kind, offering_id, file_id, actor, len(content), sha256(content).hexdigest()
        )
