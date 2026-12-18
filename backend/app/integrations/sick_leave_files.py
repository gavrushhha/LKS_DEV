"""Подписанная загрузка справок и сохранение проверенного файла в закрытом S3."""

import asyncio
from collections.abc import Callable
from typing import Any, Protocol, TypeVar
from uuid import UUID

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from app.core.config import settings
from app.core.errors import ApiError
from app.schemas.sick_leave import SickLeaveUploadForm

T = TypeVar("T")


class SickLeaveFiles(Protocol):
    """Граница файлового хранилища для справок."""

    async def upload_form(self, file_id: UUID, media_type: str, size: int) -> SickLeaveUploadForm:
        """Выдать форму загрузки для назначенного сервером файла."""
        ...

    async def seal(self, file_id: UUID, media_type: str, size: int) -> None:
        """Проверить загруженные байты и сохранить защищённую копию."""
        ...

    async def download(self, file_id: UUID, media_type: str, size: int) -> bytes:
        """Прочитать только проверенную копию отправленного файла."""
        ...


class S3SickLeaveFiles:
    """Адаптер S3 с ограниченной загрузкой и отделением отправленного файла."""

    def _client(self) -> Any:
        if not (
            settings.sick_leave_s3_bucket
            and settings.sick_leave_s3_access_key.get_secret_value()
            and settings.sick_leave_s3_secret_key.get_secret_value()
        ):
            raise ApiError(503, "sick_leave_files_unavailable", "Хранилище справок не настроено")
        return boto3.client(
            "s3",
            endpoint_url=settings.sick_leave_s3_endpoint_url or None,
            region_name=settings.sick_leave_s3_region,
            aws_access_key_id=settings.sick_leave_s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.sick_leave_s3_secret_key.get_secret_value(),
            config=Config(
                signature_version="s3v4", connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}
            ),
        )

    async def upload_form(self, file_id: UUID, media_type: str, size: int) -> SickLeaveUploadForm:
        """Подписать форму с точным размером и типом без доступа к другим объектам."""

        def sign() -> SickLeaveUploadForm:
            client = self._client()
            try:
                data = client.generate_presigned_post(
                    Bucket=settings.sick_leave_s3_bucket,
                    Key=f"sick-leaves/uploads/{file_id}",
                    Fields={"Content-Type": media_type},
                    Conditions=[{"Content-Type": media_type}, ["content-length-range", size, size]],
                    ExpiresIn=900,
                )
                return SickLeaveUploadForm.model_validate(data)
            finally:
                client.close()

        return await self._execute(sign)

    async def seal(self, file_id: UUID, media_type: str, size: int) -> None:
        """Скопировать проверенные байты в ключ, недоступный форме загрузки."""

        def store() -> None:
            client = self._client()
            try:
                content = self._read(client, f"sick-leaves/uploads/{file_id}", media_type, size)
                key = f"sick-leaves/submitted/{file_id}"
                try:
                    client.put_object(
                        Bucket=settings.sick_leave_s3_bucket,
                        Key=key,
                        Body=content,
                        ContentType=media_type,
                        IfNoneMatch="*",
                    )
                except ClientError as exc:
                    # Отмена HTTP-запроса или потеря ответа S3 не отменяет уже начатую запись.
                    if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                        raise
                    if self._read(client, key, media_type, size) != content:
                        raise ApiError(
                            409, "sick_leave_file_conflict", "Файл уже сохранён с другим содержимым"
                        ) from None
            finally:
                client.close()

        await self._execute(store)

    def _read(self, client: Any, key: str, media_type: str, size: int) -> bytes:
        obj = client.get_object(Bucket=settings.sick_leave_s3_bucket, Key=key)
        body = obj["Body"]
        try:
            if obj["ContentLength"] != size or obj.get("ContentType") != media_type:
                raise ApiError(
                    409, "sick_leave_file_invalid", "Размер или тип файла не совпадает с заявленным"
                )
            content: bytes = body.read(size + 1)
        finally:
            body.close()
        signatures = {
            "application/pdf": b"%PDF-",
            "image/png": b"\x89PNG\r\n\x1a\n",
            "image/jpeg": b"\xff\xd8\xff",
        }
        if len(content) != size or not content.startswith(signatures[media_type]):
            raise ApiError(
                409, "sick_leave_file_invalid", "Содержимое файла не соответствует заявленному типу"
            )
        return content

    async def download(self, file_id: UUID, media_type: str, size: int) -> bytes:
        """Прочитать отправленный файл без выдачи клиенту ключа или S3-ссылки."""

        def read() -> bytes:
            client = self._client()
            try:
                return self._read(client, f"sick-leaves/submitted/{file_id}", media_type, size)
            finally:
                client.close()

        try:
            return await self._execute(read)
        except ApiError as exc:
            if exc.code == "sick_leave_file_missing":
                raise ApiError(404, "sick_leave_file_missing", "Файл справки не найден") from exc
            raise

    async def _execute(self, operation: Callable[[], T]) -> T:
        try:
            return await asyncio.to_thread(operation)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404", "NotFound"}:
                raise ApiError(409, "sick_leave_file_missing", "Файл справки ещё не загружен") from exc
            raise ApiError(503, "sick_leave_files_unavailable", "Хранилище справок недоступно") from exc
        except (BotoCoreError, OSError, TimeoutError) as exc:
            raise ApiError(503, "sick_leave_files_unavailable", "Хранилище справок недоступно") from exc


def get_sick_leave_files() -> SickLeaveFiles:
    """Получить заменяемый адаптер хранилища без сетевого обращения при проверке прав."""
    return S3SickLeaveFiles()
