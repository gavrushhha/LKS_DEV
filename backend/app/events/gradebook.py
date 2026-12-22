"""Транзакционное обновление версии прогресса при изменении его входов."""

from collections.abc import Iterable
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.events.outbox import publish
from app.events.types import GRADEBOOK_UPDATED
from app.models.gradebook import GradebookJournalPlan, TranscriptSnapshot

GradebookChange = Literal["source_projection", "journal_grade", "statement", "retake_state"]


async def mark_gradebook_updated(
    session: AsyncSession, student_ids: Iterable[UUID], reason: GradebookChange
) -> None:
    """Сменить ревизию зачётки и поставить уведомление в outbox транзакции."""
    target_ids = frozenset(student_ids)
    if not target_ids:
        return
    revision = uuid4()
    for model in (TranscriptSnapshot, GradebookJournalPlan):
        ids = (
            await session.scalars(
                select(model.student_id)
                .where(model.student_id.in_(target_ids))
                .order_by(model.student_id)
                .with_for_update()
            )
        ).all()
        if ids:
            await session.execute(
                update(model).where(model.student_id.in_(ids)).values(progress_revision=revision)
            )
    for student_id in sorted(target_ids):
        await publish(
            session,
            GRADEBOOK_UPDATED,
            str(student_id),
            {"student_id": str(student_id), "revision": str(revision), "reason": reason},
        )
