"""Чтение разрешённых входов сводки до расчёта и агрегации."""

import asyncio
from dataclasses import dataclass
from typing import TypeVar
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.grading_rules import GradingAttendanceBasis, GradingStudentSource
from app.models.grading_scale import GradingScale as GradingScaleModel
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering
from app.repositories.grading_rules import CheckedRules, GradingRuleRepository
from app.repositories.journal_read_scope import JournalReadScope
from app.schemas.dictionaries import GradingScale

_INPUT_BATCH_SIZE = 512
_InputRow = TypeVar("_InputRow")


@dataclass(frozen=True)
class SummaryInputs:
    """Уже ограниченные SQL входы провайдера, не общий групповой снимок."""

    offering_id: UUID
    grading_scale: GradingScale | None
    students: tuple[JournalStudent, ...]
    grades: tuple[Grade, ...]
    attendance: tuple[Attendance, ...]
    lessons: tuple[Lesson, ...]
    whole_group: bool
    rules: CheckedRules | None = None
    student_links: tuple[GradingStudentSource, ...] = ()
    attendance_basis: tuple[GradingAttendanceBasis, ...] = ()


class JournalSummaryRepository:
    """Проекции студентов и исходных записей в подтверждённой области."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию общего пула приложения."""
        self._session = session

    async def _read_rows(self, query: Select[_InputRow]) -> tuple[_InputRow, ...]:
        """Материализовать входы порциями с точкой отмены между ними."""
        result = await self._session.stream_scalars(query.execution_options(yield_per=_INPUT_BATCH_SIZE))
        rows: list[_InputRow] = []
        try:
            async for batch in result.partitions(_INPUT_BATCH_SIZE):
                rows.extend(batch)
                await asyncio.sleep(0)
        finally:
            await result.close()
        return tuple(rows)

    async def count_students(self, scope: JournalReadScope, offering_id: UUID) -> int:
        """Подсчитать доступных студентов без загрузки оценок и посещаемости."""
        result = await self._session.scalar(
            select(func.count(JournalStudent.id))
            .join(Offering, Offering.group_id == JournalStudent.group_id)
            .where(Offering.id == offering_id, scope.offering_predicate(), scope.student_predicate())
        )
        return int(result or 0)

    async def read(
        self, scope: JournalReadScope, offering_id: UUID, student_id: UUID | None = None
    ) -> SummaryInputs:
        """Отфильтровать каждую категорию входов до передачи расчётному провайдеру."""
        visible = (
            select(JournalStudent.id)
            .join(Offering, Offering.group_id == JournalStudent.group_id)
            .where(Offering.id == offering_id, scope.offering_predicate(), scope.student_predicate())
        )
        if student_id is not None:
            visible = visible.where(JournalStudent.id == student_id)
        students = await self._read_rows(select(JournalStudent).where(JournalStudent.id.in_(visible)))
        grades = await self._read_rows(
            select(Grade).where(
                Grade.offering_id == offering_id,
                Grade.student_id.in_(visible),
                Grade.deleted_at.is_(None),
            )
        )
        attendance = await self._read_rows(
            select(Attendance)
            .join(Lesson, Lesson.id == Attendance.lesson_id)
            .where(
                Lesson.offering_id == offering_id,
                Attendance.student_id.in_(visible),
                Attendance.deleted_at.is_(None),
            )
        )
        lessons = await self._read_rows(
            select(Lesson)
            .join(Offering, Offering.id == Lesson.offering_id)
            .where(Lesson.offering_id == offering_id, scope.offering_predicate())
        )
        whole_group = bool(
            await self._session.scalar(
                select(Offering.id).where(
                    Offering.id == offering_id, scope.full_offering_predicate(), scope.offering_predicate()
                )
            )
        )
        scale = await self._session.scalar(
            select(GradingScaleModel)
            .join(Offering, Offering.grading_scale_id == GradingScaleModel.id)
            .where(Offering.id == offering_id, scope.offering_predicate())
        )
        offering = await self._session.scalar(
            select(Offering).where(Offering.id == offering_id, scope.offering_predicate())
        )
        rules = await GradingRuleRepository(self._session).read(offering) if offering is not None else None
        links = await self._read_rows(
            select(GradingStudentSource).where(
                GradingStudentSource.offering_id == offering_id,
                GradingStudentSource.student_id.in_(visible),
            )
        )
        attendance_basis = await self._read_rows(
            select(GradingAttendanceBasis).where(
                GradingAttendanceBasis.offering_id == offering_id,
                GradingAttendanceBasis.student_id.in_(visible),
            )
        )
        return SummaryInputs(
            offering_id,
            GradingScale.model_validate(scale) if scale else None,
            students,
            grades,
            attendance,
            lessons,
            whole_group,
            rules,
            links,
            attendance_basis,
        )
