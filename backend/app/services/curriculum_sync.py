"""Синхронизация подтверждённого учебного плана с локальным резервом."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.repositories.curriculum import find_plan_id
from app.services.curriculum_import import import_confirmed_plan
from app.source.tandem.curriculum import CurriculumSource, CurriculumSourceUnavailable

logger = get_logger(__name__)


@dataclass(frozen=True)
class CurriculumSyncResult:
    """Результат сверки учебного плана."""

    status: Literal["current", "cached", "missing"]
    plan_id: UUID | None


async def sync_curriculum_plan(
    session: AsyncSession, source: CurriculumSource, student_id: UUID, year: int
) -> CurriculumSyncResult:
    """Сверить и сохранить план под транзакционной блокировкой периода."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:target, 0))"),
            {"target": f"lks.curriculum:{student_id}:{year}"},
        )
    try:
        snapshot = await source.read_curriculum(student_id, year)
        if snapshot is not None and (snapshot.student_id, snapshot.year) != (student_id, year):
            raise CurriculumSourceUnavailable("Снимок источника относится к другому студенту или году")
    except CurriculumSourceUnavailable as exc:
        plan_id = await find_plan_id(session, student_id, year)
        if plan_id is None:
            raise ApiError(
                503, "curriculum_source_unavailable", "Источник учебных планов недоступен"
            ) from exc
        logger.warning("curriculum_source_unavailable", error_type=type(exc).__name__)
        return CurriculumSyncResult(status="cached", plan_id=plan_id)

    if snapshot is None:
        plan_id = await find_plan_id(session, student_id, year)
        return CurriculumSyncResult(status="cached" if plan_id is not None else "missing", plan_id=plan_id)
    try:
        plan_id = await import_confirmed_plan(session, snapshot, source_kind=source.kind)
    except ApiError as exc:
        if exc.code not in {
            "curriculum_snapshot_conflict",
            "invalid_curriculum_discipline",
            "invalid_curriculum_offering",
        }:
            raise
        plan_id = await find_plan_id(session, student_id, year)
        if plan_id is None:
            raise
        logger.warning("curriculum_snapshot_rejected", reason=exc.code)
        return CurriculumSyncResult(status="cached", plan_id=plan_id)
    return CurriculumSyncResult(status="current", plan_id=plan_id)
