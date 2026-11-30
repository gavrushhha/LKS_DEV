"""Чтение шкал оценивания из БД ЛКС с обработкой отказов источника."""

import asyncio

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.schemas.dictionaries import GradingScale

logger = get_logger(__name__)

_LIST_GRADING_SCALES = text("""
    SELECT id, name, "values", pass_value, brs_thresholds
    FROM education.grading_scale
    ORDER BY name, id
""")


class GradingScaleRepository:
    """Хранилище шкал, использующее сессию общего пула приложения."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию БД ЛКС через зависимости приложения."""
        self._session = session

    async def list_all(self) -> list[GradingScale]:
        """Прочитать и проверить шкалы либо вернуть управляемую ошибку источника."""
        try:
            async with asyncio.timeout(settings.dictionary_source_timeout_seconds):
                result = await self._session.execute(_LIST_GRADING_SCALES)
                return [GradingScale.model_validate(dict(row)) for row in result.mappings()]
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("grading_scale_source_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "grading_scale_source_unavailable", "Источник шкал недоступен") from exc
        except ValidationError as exc:
            logger.warning("grading_scale_data_invalid", error_type=type(exc).__name__)
            raise ApiError(503, "grading_scale_data_invalid", "Некорректные данные шкалы") from exc
