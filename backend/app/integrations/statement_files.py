"""Хранение бинарных выгрузок в закрытом S3 без выдачи публичных ссылок."""

import asyncio
from typing import Protocol

from app.core.errors import ApiError
from app.core.logging import get_logger

logger = get_logger(__name__)


class S3Client(Protocol):
    """Минимальная граница синхронного SDK объектного хранилища."""

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object:
        """Сохранить объект без назначения публичного ACL."""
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
