"""Входы расчёта ведомости в текущей транзакции и точной области студентов."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.grading_rules import GradingStudentSource
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering
from app.repositories.grading_rules import GradingRuleRepository
from app.repositories.journal_summary import SummaryInputs


class StatementRatingRepository:
    """Локальные SQL-входы без открытия дополнительной сессии или транзакции."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию запроса, уже удерживающего блокировку offering."""
        self._session = session

    async def read(self, offering_id: UUID, student_ids: tuple[UUID, ...]) -> SummaryInputs:
        """Прочитать действующие записи и проверенный снимок правил общего ядра."""
        offering = await self._session.get(Offering, offering_id)
        if offering is None:
            raise ApiError(503, "statement_rating_mapping_inconsistent", "Дисциплина расчёта не найдена")
        checked = await GradingRuleRepository(self._session).read(offering)
        students = tuple(
            await self._session.scalars(select(JournalStudent).where(JournalStudent.id.in_(student_ids)))
        )
        links = tuple(
            await self._session.scalars(
                select(GradingStudentSource).where(
                    GradingStudentSource.offering_id == offering_id,
                    GradingStudentSource.student_id.in_(student_ids),
                )
            )
        )
        lessons = tuple(await self._session.scalars(select(Lesson).where(Lesson.offering_id == offering_id)))
        grades = tuple(
            await self._session.scalars(
                select(Grade).where(
                    Grade.offering_id == offering_id,
                    Grade.student_id.in_(student_ids),
                    Grade.deleted_at.is_(None),
                )
            )
        )
        attendance = tuple(
            await self._session.scalars(
                select(Attendance)
                .join(Lesson)
                .where(
                    Lesson.offering_id == offering_id,
                    Attendance.student_id.in_(student_ids),
                    Attendance.deleted_at.is_(None),
                )
            )
        )
        return SummaryInputs(offering_id, None, students, grades, attendance, lessons, False, checked, links)
