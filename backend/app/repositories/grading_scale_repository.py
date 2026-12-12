"""Чтение шкал оценивания из БД ЛКС через ORM-модель с обработкой отказов источника."""

import asyncio

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.grading_scale import GradingScale as GradingScaleModel
from app.schemas.dictionaries import GradingScale, GradingScaleCreate

logger = get_logger(__name__)


class GradingScaleRepository:
    """Хранилище шкал, использующее сессию общего пула приложения."""

    def __init__(self, session: AsyncSession, *, timeout_seconds: float = 10.0) -> None:
        """Принять сессию БД ЛКС и таймаут чтения через зависимости приложения."""
        self._session = session
        self._timeout_seconds = timeout_seconds

    async def create_local(self, data: GradingScaleCreate) -> GradingScale:
        """Сохранить локальный шаблон, не отправляя его в очередь Тандема."""
        async with self._session.begin():
            if self._session.get_bind().dialect.name == "postgresql":
                await self._session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
            model = GradingScaleModel(**data.model_dump(mode="json"))
            self._session.add(model)
            await self._session.flush()
            result = GradingScale.model_validate(model)
        return result

    async def list_all(self) -> list[GradingScale]:
        """Прочитать и проверить шкалы либо вернуть управляемую ошибку источника."""
        try:
            async with asyncio.timeout(self._timeout_seconds):
                statement = select(GradingScaleModel).order_by(GradingScaleModel.name, GradingScaleModel.id)
                rows = (await self._session.scalars(statement)).all()
                return [GradingScale.model_validate(row) for row in rows]
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("grading_scale_source_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Источник шкал недоступен") from exc
        except ValidationError as exc:
            logger.warning("grading_scale_data_invalid", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Некорректные данные шкалы") from exc
