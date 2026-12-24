"""Запросы к назначениям и редакциям дисциплин в ЛКС."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import ColumnElement, String, Uuid, any_, false, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.courses import DisciplineOffering, FosVersion, RpdVersion
from app.models.journal import JournalStudent, Offering
from app.repositories.statement_state import read_statement_status, require_writable_statement
from app.schemas.courses import Course, DocumentKind, VersionInfo


@dataclass(frozen=True)
class CourseArea:
    """Независимые основания доступа к конкретной операции."""

    teacher: UUID | None = None
    student: UUID | None = None
    groups: tuple[str, ...] = ()
    offerings: tuple[UUID, ...] = ()

    def predicate(self) -> ColumnElement[bool]:
        """Не смешивать студенческую группу с областями других ролей."""
        terms: list[ColumnElement[bool]] = []
        if self.teacher is not None:
            terms.append(Offering.teacher_id == self.teacher)
        if self.student is not None:
            terms.append(
                select(1)
                .where(JournalStudent.id == self.student, JournalStudent.group_id == Offering.group_id)
                .exists()
            )
        if self.groups:
            terms.append(Offering.group_id == any_(literal(list(self.groups), type_=ARRAY(String()))))
        if self.offerings:
            terms.append(Offering.id == any_(literal(list(self.offerings), type_=ARRAY(Uuid()))))
        return or_(false(), *terms)


@dataclass(frozen=True)
class CourseFilters:
    """Сужающие выборку параметры списка либо адрес конкретного документа."""

    offering_id: UUID | None = None
    teacher_id: UUID | None = None
    period_id: UUID | None = None
    group_id: str | None = None

    def conditions(self) -> list[ColumnElement[bool]]:
        """Применить одинаковые фильтры к кандидатам и итоговой выборке."""
        conditions: list[ColumnElement[bool]] = [DisciplineOffering.active.is_(True)]
        if self.offering_id is not None:
            conditions.append(Offering.id == self.offering_id)
        if self.teacher_id is not None:
            conditions.append(Offering.teacher_id == self.teacher_id)
        if self.period_id is not None:
            conditions.append(Offering.period_id == self.period_id)
        if self.group_id is not None:
            conditions.append(Offering.group_id == self.group_id)
        return conditions


class CourseRepository:
    """Закрепления и независимая нумерация двух видов документов."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию БД ЛКС."""
        self._session = session

    async def candidates(self, area: CourseArea, filters: CourseFilters) -> list[tuple[UUID, str]]:
        """Получить только активные назначения из разрешённых серверных областей."""
        rows = await self._session.execute(
            select(Offering.id, Offering.group_id)
            .join(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
            .where(area.predicate(), *filters.conditions())
            .order_by(Offering.id)
        )
        return [(row.id, row.group_id) for row in rows]

    async def courses(
        self,
        scope: frozenset[UUID],
        filters: CourseFilters,
        area: CourseArea,
        limit: int,
        offset: int,
    ) -> list[Course]:
        """Отфильтровать доступные назначения до пагинации."""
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
            .join(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
            .where(Offering.id == any_(allowed), area.predicate(), *filters.conditions())
        )
        results = await self._session.execute(query.order_by(Offering.id).offset(offset).limit(limit))
        return [Course.model_validate(row) for row in results.mappings()]

    async def lock(self, offering_id: UUID) -> None:
        """Дождаться импорта и сериализовать публикацию до повторной авторизации."""
        query = select(Offering.id).where(Offering.id == offering_id).with_for_update()
        if await self._session.scalar(query) is None:
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине")

    async def require_open(self, offering_id: UUID) -> None:
        """Проверить состояние до загрузки PDF и под блокировкой перед публикацией."""
        require_writable_statement(await read_statement_status(self._session, offering_id), closed_status=409)

    async def append(
        self, kind: DocumentKind, offering_id: UUID, file_id: UUID, actor_id: UUID, size: int, digest: str
    ) -> VersionInfo:
        """Опубликовать следующую редакцию только после успешной записи в хранилище."""
        model = RpdVersion if kind == "rpd" else FosVersion
        await self.require_open(offering_id)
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
