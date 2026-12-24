"""Запросы к назначениям и редакциям дисциплин в ЛКС."""

from uuid import UUID

from sqlalchemy import Uuid, any_, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.courses import DisciplineOffering, FosVersion, RpdVersion
from app.models.journal import Offering
from app.schemas.courses import Course, DocumentKind, VersionInfo


class CourseRepository:
    """Закрепления и независимая нумерация двух видов документов."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию БД ЛКС."""
        self._session = session

    async def courses(
        self,
        scope: frozenset[UUID],
        period_id: UUID | None,
        group_id: str | None,
        teacher_id: UUID | None,
        limit: int,
        offset: int,
    ) -> list[Course]:
        """Отфильтровать доступные назначения до пагинации, сохранив видимость старых строк."""
        if not scope:
            return []
        # asyncpg ограничивает число отдельных параметров даже при LIMIT 1.
        allowed = literal(list(scope), type_=ARRAY(Uuid()))
        query = (
            select(
                Offering.id.label("offering_id"),
                Offering.teacher_id,
                Offering.curriculum_unit_id,
                Offering.group_id,
                Offering.period_id,
                DisciplineOffering.title,
            )
            .outerjoin(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
            .where(Offering.id == any_(allowed), DisciplineOffering.active.is_not(False))
        )
        if teacher_id is not None:
            query = query.where(Offering.teacher_id == teacher_id)
        if period_id is not None:
            query = query.where(Offering.period_id == period_id)
        if group_id is not None:
            query = query.where(Offering.group_id == group_id)
        results = await self._session.execute(query.order_by(Offering.id).offset(offset).limit(limit))
        return [Course.model_validate(row) for row in results.mappings()]

    async def require(self, offering_id: UUID, *, lock: bool = False) -> None:
        """Проверить наличие назначения, при публикации сериализовать нумерацию версий."""
        query = select(Offering.id).where(Offering.id == offering_id)
        if lock:
            query = query.with_for_update()
        if await self._session.scalar(query) is None:
            raise ApiError(404, "course_not_found", "Закрепление не найдено")

    async def append(
        self, kind: DocumentKind, offering_id: UUID, file_id: UUID, actor_id: UUID, size: int, digest: str
    ) -> VersionInfo:
        """Опубликовать следующую редакцию только после успешной записи в хранилище."""
        model = RpdVersion if kind == "rpd" else FosVersion
        await self.require(offering_id, lock=True)
        last = await self._session.scalar(
            select(func.max(model.version)).where(model.offering_id == offering_id)
        )
        record = model(
            id=file_id,
            offering_id=offering_id,
            version=(last or 0) + 1,
            created_by=actor_id,
            size=size,
            sha256=digest,
        )
        self._session.add(record)
        await self._session.flush()
        info = VersionInfo.model_validate(record)
        await self._session.commit()
        return info

    async def versions(
        self,
        kind: DocumentKind,
        offering_id: UUID,
        *,
        limit: int,
        offset: int = 0,
        version: int | None = None,
    ) -> list[VersionInfo]:
        """Получить историю по убыванию версии либо явно выбранную редакцию."""
        model = RpdVersion if kind == "rpd" else FosVersion
        query = select(model).where(model.offering_id == offering_id)
        if version is not None:
            query = query.where(model.version == version)
        rows = await self._session.scalars(query.order_by(model.version.desc()).offset(offset).limit(limit))
        return [VersionInfo.model_validate(record) for record in rows]
