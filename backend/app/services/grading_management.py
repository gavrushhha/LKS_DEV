"""Версии локальных шаблонов и разрешённые изменения без записи в мастер-систему."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.models.grading_management import (
    AppliedGradingScaleHistory,
    GradingScaleVersion,
    OfferingGradingRevision,
)
from app.models.grading_scale import GradingScale as ScaleModel
from app.models.journal import AuditRecord, Offering
from app.schemas.grading_management import GradingScaleReplace, GradingScaleVersionResponse
from app.services.resource_grading_scales import ResourceGradingScaleService


class LocalScaleVersions:
    """Неизменяемые версии использованных шаблонов с серверным контролем записи."""

    def __init__(
        self, session: AsyncSession, access: AccessClient, reader: ResourceGradingScaleService
    ) -> None:
        """Принять общие зависимости и прежнее scoped-чтение."""
        self._session, self._access, self._reader = session, access, reader

    async def read(self, user: User, scale_id: UUID) -> GradingScaleVersionResponse:
        """Получить связанную версию, включая исторически используемую архивную."""
        scales = await self._reader.read(user, scale_id=scale_id)
        if not scales:
            raise ApiError(403, "insufficient_scope", "Нет доступа к версии шкалы")
        metadata = await self._session.get(GradingScaleVersion, scale_id)
        return GradingScaleVersionResponse(
            **scales[0].model_dump(),
            family_id=metadata.family_id if metadata else scale_id,
            version=metadata.version if metadata else 1,
            archived=metadata.archived if metadata else False,
        )

    async def _write(self, user: User, scale_id: UUID) -> tuple[ScaleModel, GradingScaleVersion]:
        if not set(user.roles) & {"methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Изменение шаблона недоступно")
        grade_actor_id(user)
        if not await self._access.has_access(user.id, "grading_scale", str(scale_id), "write"):
            raise ApiError(403, "insufficient_scope", "Нет ресурсного права записи шаблона")
        scale = await self._session.scalar(
            select(ScaleModel).where(ScaleModel.id == scale_id).with_for_update()
        )
        if scale is None:
            raise ApiError(404, "not_found", "Шаблон не найден")
        metadata = await self._session.get(GradingScaleVersion, scale_id)
        if metadata is None:
            metadata = GradingScaleVersion(
                scale_id=scale_id,
                family_id=scale_id,
                version=1,
                archived=False,
                created_by=None,
                created_at=datetime.now(UTC),
            )
            self._session.add(metadata)
            await self._session.flush()
        await self._session.scalar(
            select(ScaleModel.id).where(ScaleModel.id == metadata.family_id).with_for_update()
        )
        if self._session.get_bind().dialect.name == "postgresql":
            await self._session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        return scale, metadata

    async def replace(
        self, user: User, scale_id: UUID, data: GradingScaleReplace
    ) -> GradingScaleVersionResponse:
        """Создать новую версию, оставив существующие привязки неизменными."""
        async with self._session.begin():
            _, previous = await self._write(user, scale_id)
            if previous.archived:
                raise ApiError(409, "grading_scale_archived", "Архивная версия неизменяема")
            version = (
                await self._session.scalar(
                    select(func.max(GradingScaleVersion.version)).where(
                        GradingScaleVersion.family_id == previous.family_id
                    )
                )
            ) or 1
            scale = ScaleModel(id=uuid4(), **data.model_dump(mode="json"))
            self._session.add(scale)
            await self._session.flush()
            metadata = GradingScaleVersion(
                scale_id=scale.id,
                family_id=previous.family_id,
                version=version + 1,
                archived=False,
                created_by=grade_actor_id(user),
                created_at=datetime.now(UTC),
            )
            self._session.add(metadata)
            self._session.add(
                AuditRecord(
                    id=uuid4(),
                    entity="grading_scale",
                    entity_id=scale.id,
                    action="versioned",
                    actor_id=grade_actor_id(user),
                    before={"scale_id": str(scale_id)},
                    after=data.model_dump(mode="json")
                    | {"family_id": str(metadata.family_id), "version": metadata.version},
                    created_at=metadata.created_at,
                )
            )
            await self._session.flush()
            return GradingScaleVersionResponse(
                id=scale.id,
                **data.model_dump(),
                family_id=metadata.family_id,
                version=metadata.version,
                archived=False,
            )

    async def archive(self, user: User, scale_id: UUID) -> GradingScaleVersionResponse:
        """Скрыть из нового выбора, сохранив историческое чтение и содержимое."""
        async with self._session.begin():
            scale, metadata = await self._write(user, scale_id)
            if not metadata.archived:
                metadata.archived = True
                self._session.add(
                    AuditRecord(
                        id=uuid4(),
                        entity="grading_scale",
                        entity_id=scale_id,
                        action="archived",
                        actor_id=grade_actor_id(user),
                        before={"archived": False},
                        after={"archived": True},
                        created_at=datetime.now(UTC),
                    )
                )
            await self._session.flush()
            from app.schemas.dictionaries import GradingScale

            return GradingScaleVersionResponse(
                **GradingScale.model_validate(scale).model_dump(),
                family_id=metadata.family_id,
                version=metadata.version,
                archived=True,
            )

    async def delete(self, user: User, scale_id: UUID) -> None:
        """Удалить только неиспользованную версию без потомков/исторических ссылок."""
        async with self._session.begin():
            _, metadata = await self._write(user, scale_id)
            used = await self._session.scalar(
                select(Offering.id).where(Offering.grading_scale_id == scale_id).limit(1)
            )
            history = await self._session.scalar(
                select(OfferingGradingRevision.id)
                .where(OfferingGradingRevision.scale_id == scale_id)
                .limit(1)
            )
            descendants = await self._session.scalar(
                select(GradingScaleVersion.scale_id)
                .where(GradingScaleVersion.family_id == scale_id, GradingScaleVersion.scale_id != scale_id)
                .limit(1)
            )
            previous = await self._session.scalar(
                select(AppliedGradingScaleHistory.scale_id)
                .where(AppliedGradingScaleHistory.scale_id == scale_id)
                .limit(1)
            )
            if used is not None or history is not None or descendants is not None or previous is not None:
                raise ApiError(
                    409,
                    "grading_scale_in_use",
                    "Версия используется или имеет историю; доступно архивирование",
                )
            scale = await self._session.get(ScaleModel, scale_id)
            await self._session.delete(metadata)
            await self._session.flush()
            if scale is not None:
                await self._session.delete(scale)
            self._session.add(
                AuditRecord(
                    id=uuid4(),
                    entity="grading_scale",
                    entity_id=scale_id,
                    action="deleted",
                    actor_id=grade_actor_id(user),
                    before={"scale_id": str(scale_id)},
                    after=None,
                    created_at=datetime.now(UTC),
                )
            )
