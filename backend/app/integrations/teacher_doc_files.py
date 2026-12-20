"""Подписанная загрузка и защищённые копии вложений документов в S3."""

import asyncio
from collections.abc import Callable
from typing import Any, Protocol, TypeVar
from uuid import UUID

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from app.core.config import settings
from app.core.errors import ApiError
from app.schemas.teacher_docs import UploadForm

T = TypeVar("T")


class TeacherDocFiles(Protocol):
    """Заменяемая граница хранилища вложений документа."""

    async def upload_form(self, file_id: UUID, media_type: str, size: int) -> UploadForm:
        """Выдать форму загрузки с ограниченными параметрами."""
        ...

    async def seal(self, file_id: UUID, media_type: str, size: int) -> None:
        """Проверить загрузку и сохранить неизменяемую копию."""
        ...

    async def download(self, file_id: UUID, media_type: str, size: int) -> bytes:
        """Прочитать подтверждённую копию файла."""
        ...


class S3TeacherDocFiles:
    """S3-хранилище с раздельными ключами загрузки и подтверждённых вложений."""

    def _client(self) -> Any:
        if not (
            settings.teacher_docs_s3_bucket
            and settings.teacher_docs_s3_access_key.get_secret_value()
            and settings.teacher_docs_s3_secret_key.get_secret_value()
        ):
            raise ApiError(503, "doc_files_unavailable", "Хранилище документов не настроено")
        return boto3.client(
            "s3",
            endpoint_url=settings.teacher_docs_s3_endpoint_url or None,
            region_name=settings.teacher_docs_s3_region,
            aws_access_key_id=settings.teacher_docs_s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.teacher_docs_s3_secret_key.get_secret_value(),
            config=Config(
                signature_version="s3v4", connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}
            ),
        )

    async def _execute(self, operation: Callable[[Any], T]) -> T:
        def run() -> T:
            client = self._client()
            try:
                return operation(client)
            finally:
                client.close()

        try:
            return await asyncio.to_thread(run)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404", "NotFound"}:
                raise ApiError(409, "doc_file_missing", "Файл ещё не загружен") from exc
            raise ApiError(503, "doc_files_unavailable", "Хранилище документов недоступно") from exc
        except (BotoCoreError, OSError, TimeoutError) as exc:
            raise ApiError(503, "doc_files_unavailable", "Хранилище документов недоступно") from exc

    async def upload_form(self, file_id: UUID, media_type: str, size: int) -> UploadForm:
        """Подписать загрузку ровно одного ключа с точными размером и MIME на 15 минут."""

        def sign(client: Any) -> UploadForm:
            return UploadForm.model_validate(
                client.generate_presigned_post(
                    Bucket=settings.teacher_docs_s3_bucket,
                    Key=f"teacher-docs/uploads/{file_id}",
                    Fields={"Content-Type": media_type},
                    Conditions=[{"Content-Type": media_type}, ["content-length-range", size, size]],
                    ExpiresIn=900,
                )
            )

        return await self._execute(sign)

    def _read(self, client: Any, key: str, media_type: str, size: int) -> bytes:
        obj = client.get_object(Bucket=settings.teacher_docs_s3_bucket, Key=key)
        body = obj["Body"]
        try:
            if obj["ContentLength"] != size or obj.get("ContentType") != media_type:
                raise ApiError(409, "doc_file_invalid", "Размер или тип файла не соответствует заявленному")
            content: bytes = body.read(size + 1)
        finally:
            body.close()
        if len(content) != size:
            raise ApiError(409, "doc_file_invalid", "Файл загружен не полностью")
        return content

    async def seal(self, file_id: UUID, media_type: str, size: int) -> None:
        """Защитить загруженные байты от повторной записи через прежнюю форму."""

        def store(client: Any) -> None:
            content = self._read(client, f"teacher-docs/uploads/{file_id}", media_type, size)
            key = f"teacher-docs/attachments/{file_id}"
            try:
                client.put_object(
                    Bucket=settings.teacher_docs_s3_bucket,
                    Key=key,
                    Body=content,
                    ContentType=media_type,
                    IfNoneMatch="*",
                )
            except ClientError as exc:
                if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                    raise
                if self._read(client, key, media_type, size) != content:
                    raise ApiError(
                        409, "doc_file_conflict", "Файл уже сохранён с другим содержимым"
                    ) from None

        await self._execute(store)

    async def download(self, file_id: UUID, media_type: str, size: int) -> bytes:
        """Прочитать подтверждённый файл без публичной ссылки."""
        try:
            return await self._execute(
                lambda client: self._read(client, f"teacher-docs/attachments/{file_id}", media_type, size)
            )
        except ApiError as exc:
            if exc.code == "doc_file_missing":
                raise ApiError(404, "doc_file_missing", "Файл не найден") from exc
            raise


def get_teacher_doc_files() -> TeacherDocFiles:
    """Получить адаптер без сетевых обращений до проверки прав."""
    return S3TeacherDocFiles()
