"""Кэш результата прогресса по версии подтверждённых входов."""

import asyncio
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.schemas.gradebook import GradebookProgramProgress

logger = get_logger(__name__)
_TTL_SECONDS = 300


class ProgramProgressCache:
    """Кэш из общего Redis с чтением из БД при сбое."""

    def __init__(self, redis: Redis) -> None:
        """Принять общий клиент без создания дополнительного пула."""
        self._redis = redis

    @staticmethod
    def _key(student_id: UUID, revision: UUID) -> str:
        digest = sha256(student_id.bytes + revision.bytes).hexdigest()
        return f"gradebook:progress:v1:{digest}"

    async def read(self, student_id: UUID, revision: UUID) -> GradebookProgramProgress | None:
        """Получить ответ для точной версии данных."""
        try:
            async with asyncio.timeout(0.5):
                value = await self._redis.get(self._key(student_id, revision))
            if value is not None:
                return GradebookProgramProgress.model_validate_json(value)
        except (RedisError, OSError, TimeoutError, ValidationError) as exc:
            logger.warning("gradebook_progress_cache_read_failed", error_type=type(exc).__name__)
        return None

    async def write(self, student_id: UUID, revision: UUID, result: GradebookProgramProgress) -> None:
        """Сохранить процент для версии фактически прочитанного снимка."""
        try:
            async with asyncio.timeout(0.5):
                await self._redis.set(
                    self._key(student_id, revision), result.model_dump_json(), ex=_TTL_SECONDS
                )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("gradebook_progress_cache_write_failed", error_type=type(exc).__name__)
