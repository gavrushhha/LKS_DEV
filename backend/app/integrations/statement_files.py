"""Хранение бинарных выгрузок в закрытом S3 без выдачи публичных ссылок."""

import asyncio
import os
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from app.core.errors import ApiError
from app.core.logging import get_logger

logger = get_logger(__name__)


class S3Client(Protocol):
    """Минимальная граница синхронного SDK объектного хранилища."""

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object:
        """Сохранить объект без назначения публичного ACL."""
        ...

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        """Прочитать закрытый объект через служебный SDK."""
        ...

    def delete_object(self, *, Bucket: str, Key: str) -> object:
        """Удалить объект при откате его регистрации."""
        ...

    def close(self) -> None:
        """Закрыть HTTP-пул SDK."""
        ...


class S3StatementFiles:
    """Заменяемый адаптер S3 для файлов ведомостей."""

    def __init__(self, client: S3Client, bucket: str) -> None:
        """Принять созданный в lifespan клиент и выделенный bucket."""
        self._client, self._bucket = client, bucket

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        """Дождаться сохранения закрытого объекта или вернуть контролируемую недоступность."""
        try:
            await asyncio.to_thread(
                self._client.put_object, Bucket=self._bucket, Key=key, Body=content, ContentType=media_type
            )
        except Exception as exc:
            logger.warning("statement_file_store_failed", error_type=type(exc).__name__)
            raise ApiError(503, "statement_files_unavailable", "Хранилище ведомостей недоступно") from exc

    async def get(self, key: str) -> bytes:
        """Прочитать закрытый объект без выдачи публичного ACL."""

        def read() -> bytes:
            body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
            try:
                content = body.read()
                if not isinstance(content, bytes):
                    raise TypeError("Некорректное тело объекта")
                return content
            finally:
                body.close()

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("statement_file_read_failed", error_type=type(exc).__name__)
            raise ApiError(503, "statement_files_unavailable", "Хранилище ведомостей недоступно") from exc

    async def delete(self, key: str) -> None:
        """Удалить закрытый объект при ошибке фиксации метаданных."""
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
        except Exception as exc:
            logger.warning("statement_file_delete_failed", error_type=type(exc).__name__)
            raise ApiError(503, "statement_files_unavailable", "Хранилище ведомостей недоступно") from exc


class LocalStatementFiles:
    """Долговременное dev-хранилище для проверки сохранности выгрузок."""

    def __init__(self, root: Path) -> None:
        """Принять явный корень без подмены files service API."""
        self._root = root.resolve()

    def _write(self, key: str, content: bytes) -> None:
        path = self._root.joinpath(*key.split("/"))
        if ".." in key.split("/") or not path.resolve().is_relative_to(self._root):
            raise ValueError("Ключ файла выходит за пределы хранилища")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + str(uuid4()) + ".tmp")
        try:
            temporary.write_bytes(content)
            if sha256(temporary.read_bytes()).digest() != sha256(content).digest():
                raise OSError("Контрольная сумма файла не совпадает")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        """Атомарно сохранить выгрузку до бинарной выдачи без публичной ссылки."""
        try:
            await asyncio.to_thread(self._write, key, content)
        except (OSError, ValueError) as exc:
            logger.warning("statement_local_store_failed", error_type=type(exc).__name__)
            raise ApiError(503, "statement_files_unavailable", "Локальное хранилище недоступно") from exc

    async def get(self, key: str) -> bytes:
        """Прочитать сохранённые байты только внутри настроенного корня."""
        try:
            path = self._root.joinpath(*key.split("/")).resolve()
            if ".." in key.split("/") or not path.is_relative_to(self._root):
                raise ValueError("Ключ файла выходит за пределы хранилища")
            return await asyncio.to_thread(path.read_bytes)
        except (OSError, ValueError) as exc:
            logger.warning("statement_local_read_failed", error_type=type(exc).__name__)
            raise ApiError(503, "statement_files_unavailable", "Локальный файл недоступен") from exc

    async def delete(self, key: str) -> None:
        """Удалить локальный объект при ошибке фиксации метаданных."""
        try:
            path = self._root.joinpath(*key.split("/")).resolve()
            if ".." in key.split("/") or not path.is_relative_to(self._root):
                raise ValueError("Ключ файла выходит за пределы хранилища")
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except (OSError, ValueError) as exc:
            logger.warning("statement_local_delete_failed", error_type=type(exc).__name__)
            raise ApiError(503, "statement_files_unavailable", "Локальный файл недоступен") from exc
