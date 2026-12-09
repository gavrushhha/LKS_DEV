"""Чтение ведомостей с ограничением области доступа."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.models.journal import Offering, Statement, StatementStatus


@dataclass(frozen=True)
class StatementReadScope:
    """Разрешённые дисциплины преподавателя и группы куратора."""

    all_offerings: bool = False
    teacher_id: UUID | None = None
    group_ids: tuple[str, ...] = ()


def statement_query(scope: StatementReadScope) -> Select[Statement]:
    """Ограничить запрос ведомостей разрешёнными дисциплинами и группами."""
    query = select(Statement).join(Offering, Statement.offering_id == Offering.id)
    if scope.all_offerings:
        return query
    conditions = []
    if scope.teacher_id is not None:
        conditions.append(Offering.teacher_id == scope.teacher_id)
    if scope.group_ids:
        conditions.append(Offering.group_id.in_(scope.group_ids))
    return query.where(or_(false(), *conditions))


class StatementRepository:
    """Получение сохранённых ведомостей из базы."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, statement_id: UUID, scope: StatementReadScope) -> Statement | None:
        """Получить доступную ведомость по идентификатору."""
        query = statement_query(scope).where(Statement.id == statement_id)
        return (await self._session.scalars(query)).one_or_none()

    async def list(
        self,
        scope: StatementReadScope,
        *,
        offering_id: UUID | None = None,
        period_id: UUID | None = None,
        status: StatementStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Statement]:
        """Получить страницу доступных ведомостей с фильтрами."""
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Некорректные параметры страницы")
        query = statement_query(scope)
        if offering_id is not None:
            query = query.where(Statement.offering_id == offering_id)
        if period_id is not None:
            query = query.where(Statement.period_id == period_id)
        if status is not None:
            query = query.where(Statement.status == status.value)
        query = query.order_by(Statement.id).limit(limit).offset(offset)
        return list((await self._session.scalars(query)).all())
