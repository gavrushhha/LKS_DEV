"""Защищённая сводка с отдельной границей готовности расчётного провайдера."""

from typing import Protocol
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.repositories.journal_summary import JournalSummaryRepository, SummaryInputs
from app.schemas.common import Ref
from app.schemas.summary import JournalSummary, StudentSummary
from app.services.journal_read_access import JournalReadAccess

logger = get_logger(__name__)


class SummaryCalculationProvider(Protocol):
    """Провайдер согласованного расчёта над уже разрешёнными входами."""

    async def calculate(self, inputs: SummaryInputs) -> list[StudentSummary]:
        """Вычислить показатели только переданных студентов."""
        ...


class JournalSummaryService:
    """Авторизация, SQL-проекция и защита результата расчёта."""

    def __init__(
        self,
        repository: JournalSummaryRepository,
        access: JournalReadAccess,
        calculation: SummaryCalculationProvider,
    ) -> None:
        """Принять репозиторий, область чтения и заменяемый расчёт."""
        self._repository = repository
        self._access = access
        self._calculation = calculation

    async def read(self, user: User, offering_id: UUID, student_id: UUID | None = None) -> JournalSummary:
        """Авторизовать запрос до чтения и ограничить входы и выходные строки."""
        scope = await self._access.authorize(user, offering_id)
        try:
            inputs = await self._repository.read(scope, offering_id, student_id)
            rows = await self._calculation.calculate(inputs)
        except ApiError as exc:
            if exc.code.startswith("brs_"):
                logger.warning("brs_summary_unavailable", code=exc.code)
            raise
        students = {str(student.id): student for student in inputs.students}
        projected = [
            row.model_copy(update={"student": Ref(id=row.student.id, name=students[row.student.id].name)})
            for row in rows
            if row.student.id in students
        ]
        return JournalSummary(offering_id=offering_id, grading_scale=inputs.grading_scale, students=projected)

    async def count_students(self, user: User, offering_id: UUID) -> int:
        """Подсчитать строки в подтверждённой области без расчёта сводки."""
        scope = await self._access.authorize(user, offering_id)
        return await self._repository.count_students(scope, offering_id)

    async def authorize(self, user: User, offering_id: UUID, *, fresh: bool = False) -> None:
        """Проверить текущий доступ к дисциплине без чтения сводки."""
        await self._access.authorize(user, offering_id, fresh=fresh)
