"""Закрытые PDF учебных документов в S3 без перезаписи ключей."""

import asyncio
from hashlib import sha256
from typing import Any
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.schemas.courses import DocumentKind

logger = get_logger(__name__)


class CourseFiles:
    """Хранилище редакций с условной записью и проверкой содержимого."""

    def __init__(self, client: Any, bucket: str) -> None:
        """Принять клиент и закрытую корзину из жизненного цикла приложения."""
        self._client = client
        self._bucket = bucket

    async def put(self, kind: DocumentKind, file_id: UUID, content: bytes) -> None:
        """Записать новый объект по серверному идентификатору."""
        try:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=f"courses/{kind}/{file_id}.pdf",
                ContentType="application/pdf",
                IfNoneMatch="*",
                Body=content,
            )
        except (ClientError, BotoCoreError, OSError) as exc:
            logger.error("course_upload_failed", error_type=type(exc).__name__)
            raise ApiError(503, "course_files_unavailable", "Не удалось сохранить файл") from exc

    async def get(self, kind: DocumentKind, file_id: UUID, size: int, digest: str) -> bytes:
        """Прочитать подтверждённую версию с проверкой размера, типа и контрольной суммы."""

        def read() -> bytes:
            response = self._client.get_object(Bucket=self._bucket, Key=f"courses/{kind}/{file_id}.pdf")
            body = response["Body"]
            try:
                if response["ContentLength"] != size or response.get("ContentType") != "application/pdf":
                    raise ValueError
                content: bytes = body.read(size + 1)
                if len(content) != size or sha256(content).hexdigest() != digest:
                    raise ValueError
                return content
            finally:
                body.close()

        try:
            return await asyncio.to_thread(read)
        except (ClientError, BotoCoreError, OSError, ValueError) as exc:
            logger.error("course_download_failed", error_type=type(exc).__name__)
            raise ApiError(503, "course_files_unavailable", "Не удалось получить файл") from exc
