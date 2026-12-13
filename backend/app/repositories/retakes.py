"""Чтение и блокировки локальной проекции пересдач."""

from uuid import UUID

from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gradebook import GradebookEntry, RetakeHistory
from app.models.journal import JournalStudent, Offering, Statement


class RetakeRepository:
    """Запросы истории и сериализованный доступ к попытке."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию из общего пула."""
        self.session = session

    async def history(self, assessment_id: UUID) -> list[tuple[RetakeHistory, Statement | None]]:
        """Прочитать попытки и состояние каждой исходной ведомости."""
        rows = (
            await self.session.execute(
                select(RetakeHistory, Statement)
                .outerjoin(Statement, Statement.source_guid.cast(String) == RetakeHistory.source_statement_id)
                .where(RetakeHistory.gradebook_entry_id == assessment_id)
                .order_by(RetakeHistory.scheduled_date, RetakeHistory.id)
            )
        ).all()
        return [(attempt, statement) for attempt, statement in rows]

    async def entry(self, student_id: UUID, attempt_id: UUID) -> GradebookEntry | None:
        """Получить аттестацию только указанного студента."""
        return await self.session.scalar(
            select(GradebookEntry)
            .join(RetakeHistory, RetakeHistory.gradebook_entry_id == GradebookEntry.id)
            .where(RetakeHistory.id == attempt_id, GradebookEntry.student_id == student_id)
        )

    async def lock_offering(self, offering_id: UUID) -> Offering | None:
        """Взять общую блокировку писателей периода."""
        return await self.session.scalar(select(Offering).where(Offering.id == offering_id).with_for_update())

    async def lock_entry(self, entry_id: UUID) -> GradebookEntry:
        """Защитить привязку аттестации без блокировки её внешних ключей."""
        return (
            await self.session.scalars(
                select(GradebookEntry)
                .where(GradebookEntry.id == entry_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).one()

    async def student_group(self, student_id: UUID) -> str | None:
        """Получить подтверждённую группу локального студента."""
        return await self.session.scalar(
            select(JournalStudent.group_id).where(JournalStudent.id == student_id)
        )

    async def lock_attempt(self, attempt_id: UUID) -> RetakeHistory:
        """Повторно прочитать попытку после блокировки offering."""
        return (
            await self.session.scalars(
                select(RetakeHistory)
                .where(RetakeHistory.id == attempt_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()

    async def source_statement(self, attempt: RetakeHistory) -> Statement | None:
        """Прочитать связанную исходную ведомость для подтверждения результата."""
        return await self.session.scalar(
            select(Statement).where(Statement.source_guid.cast(String) == attempt.source_statement_id)
        )
