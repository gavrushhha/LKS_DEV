"""Чтение шкал оценивания из БД ЛКС через ORM-модель с обработкой отказов источника."""

import asyncio
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Select, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.grading_management import (
    AppliedGradingScaleHistory,
    GradingScaleVersion,
    OfferingGradingRevision,
)
from app.models.grading_scale import GradingScale as GradingScaleModel
from app.models.journal import Offering
from app.repositories.journal_read_scope import JournalReadScope
from app.schemas.dictionaries import DictionaryResult, DictionarySearch, GradingScale, GradingScaleCreate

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

    async def search(self, search: DictionarySearch) -> DictionaryResult[GradingScale]:
        """Выбрать совпадения среди действующих шаблонов по названию и ID."""
        statement = (
            select(GradingScaleModel)
            .outerjoin(GradingScaleVersion, GradingScaleVersion.scale_id == GradingScaleModel.id)
            .where(
                or_(GradingScaleVersion.archived.is_(None), GradingScaleVersion.archived.is_(False)),
                GradingScaleModel.name.icontains(search.q, autoescape=True),
            )
            .order_by(GradingScaleModel.name, GradingScaleModel.id)
            .limit(search.limit + 1)
        )
        items, truncated = await self._list(statement, search.limit)
        return DictionaryResult(items=items, truncated=truncated)

    async def resource_ids(
        self, scope: JournalReadScope, *, offering_id: UUID | None = None, scale_id: UUID | None = None
    ) -> frozenset[UUID]:
        """Прочитать только идентификаторы кандидатов в серверной области."""
        query = select(GradingScaleModel.id)
        if not scope.unrestricted or offering_id is not None:
            linked = select(Offering.grading_scale_id).where(scope.offering_predicate())
            historical = (
                select(OfferingGradingRevision.scale_id)
                .join(Offering, Offering.id == OfferingGradingRevision.offering_id)
                .where(scope.offering_predicate(), OfferingGradingRevision.status == "applied")
            )
            previous = (
                select(AppliedGradingScaleHistory.scale_id)
                .join(Offering, Offering.id == AppliedGradingScaleHistory.offering_id)
                .where(scope.offering_predicate())
            )
            if offering_id is not None:
                linked = linked.where(Offering.id == offering_id)
                historical = historical.where(Offering.id == offering_id)
                previous = previous.where(Offering.id == offering_id)
            query = query.where(GradingScaleModel.id.in_(linked.union(historical, previous)))
        if scale_id is not None:
            query = query.where(GradingScaleModel.id == scale_id)
        elif scope.unrestricted and offering_id is None:
            query = query.outerjoin(
                GradingScaleVersion, GradingScaleVersion.scale_id == GradingScaleModel.id
            ).where(or_(GradingScaleVersion.archived.is_(None), GradingScaleVersion.archived.is_(False)))
        return frozenset((await self._session.scalars(query)).all())

    async def list_authorized(self, scale_ids: frozenset[UUID]) -> list[GradingScale]:
        """Прочитать содержимое только после подтверждения ресурсных разрешений."""
        statement = (
            select(GradingScaleModel)
            .where(GradingScaleModel.id.in_(scale_ids))
            .order_by(GradingScaleModel.name, GradingScaleModel.id)
        )
        items, _ = await self._list(statement)
        return items

    async def _list(
        self, statement: Select[GradingScaleModel], limit: int | None = None
    ) -> tuple[list[GradingScale], bool]:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                rows = (await self._session.scalars(statement)).all()
                truncated = limit is not None and len(rows) > limit
                return [GradingScale.model_validate(row) for row in rows[:limit]], truncated
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("grading_scale_source_unavailable", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Источник шкал недоступен") from exc
        except ValidationError as exc:
            logger.warning("grading_scale_data_invalid", error_type=type(exc).__name__)
            raise ApiError(503, "schedule_source_unavailable", "Некорректные данные шкалы") from exc
