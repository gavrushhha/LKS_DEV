"""Доступ к БД ЛКС (схема education). Реализация — T6–T10."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal import Grade, Lesson


class JournalRepository:
    """Доступ к оценкам и другим данным журнала."""

    def __init__(self, session: AsyncSession) -> None:
        """Использовать сессию общего пула ЛКС."""
        self._session = session

    async def list_grades(
        self,
        offering_id: UUID,
        *,
        student_id: UUID | None = None,
        lesson_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[Grade]:
        """Получить активные оценки с фильтрами по занятию и его дате."""
        query = select(Grade).where(Grade.offering_id == offering_id, Grade.deleted_at.is_(None))
        if student_id is not None:
            query = query.where(Grade.student_id == student_id)
        if lesson_id is not None:
            query = query.where(Grade.lesson_id == lesson_id)
        if date_from is not None or date_to is not None:
            query = query.join(Lesson, Grade.lesson_id == Lesson.id)
            if date_from is not None:
                query = query.where(Lesson.date >= date_from)
            if date_to is not None:
                query = query.where(Lesson.date <= date_to)
        result = await self._session.scalars(query.order_by(Grade.created_at, Grade.id))
        return list(result.all())

    async def list_offerings(self, teacher_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError("T7.1")

    async def list_lessons(self, offering_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError("T7.2")

    async def upsert_grades(self, offering_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError("T8.2")
