"""Синхронизация полного учебного периода преподавателя."""

from datetime import date, datetime, timedelta, timezone
from time import monotonic
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.workload import WorkloadFact, WorkloadSnapshot
from app.repositories.workload import replace_workload, start_workload_sync
from app.source.tandem.client import TandemClient
from app.source.tandem.teaching_workload import completed_slots, read_teaching_workload, validate_period

logger = get_logger(__name__)


async def sync_workload(
    session: AsyncSession,
    source: TandemClient,
    teacher_id: UUID,
    period_id: UUID,
    date_from: date,
    date_to: date,
) -> None:
    """Загрузить все реализации преподавателя одной транзакцией без частичной публикации."""
    if date_from > date_to:
        raise ValueError("Некорректны границы учебного периода")
    started = monotonic()
    stage = "source"
    logger.info("workload_sync_started")
    try:
        await source.connect()
        stage = "assignments"
        async with session.begin():
            offerings = await start_workload_sync(session, teacher_id, period_id)
            as_of = datetime.now(timezone(timedelta(minutes=settings.journal_utc_offset_minutes)))
            plans = []
            facts: list[WorkloadFact] = []
            seen = set()
            stage = "source"
            async with source.read_snapshot() as snapshot:
                await validate_period(snapshot, period_id, date_from, date_to)
                slots = await completed_slots(snapshot, teacher_id, period_id, date_from, date_to, as_of)
                for offering in offerings:
                    details, events = await read_teaching_workload(
                        snapshot,
                        teacher_id,
                        period_id,
                        offering.curriculum_unit_id,
                        offering.group_id,
                        date_from,
                        date_to,
                        as_of,
                        offering.part_id,
                    )
                    # У потока бывает несколько групп. Для одной группы назначение должно быть единственным.
                    key = (details.part, offering.group_id)
                    if (
                        key in seen
                        or details.part != offering.part_id
                        or details.registry != offering.registry_id
                    ):
                        raise ApiError(503, "workload_ambiguous", "Назначение дисциплины неоднозначно")
                    seen.add(key)
                    plans.append(
                        WorkloadSnapshot(
                            offering_id=offering.id,
                            binding_revision=offering.binding_revision,
                            teacher_id=teacher_id,
                            period_id=period_id,
                            curriculum_unit_id=offering.curriculum_unit_id,
                            group_id=offering.group_id,
                            date_from=date_from,
                            date_to=date_to,
                            as_of=as_of,
                            cursor=max(details.items, default=0),
                            details=details.model_dump(mode="json", exclude_unset=True),
                        )
                    )
                    facts.extend(
                        WorkloadFact(
                            offering_id=offering.id,
                            teacher_id=teacher_id,
                            period_id=period_id,
                            source="schedule",
                            work_type=event.work_type,
                            event_id=event.event_id,
                            lesson_date=event.lesson_date,
                            hours=event.hours,
                        )
                        for event in events
                    )
            stage = "assignments"
            completed = {fact.event_id for fact in facts}
            if slots - completed:
                logger.warning("workload_unmatched_slots", unmatched_count=len(slots - completed))
            if not offerings:
                raise ApiError(404, "workload_not_found", "Нет назначений за учебный период")
            stage = "publish"
            await replace_workload(session, offerings, plans, facts)
    except Exception as exc:
        logger.error(
            "workload_sync_failed",
            stage=stage,
            error_type=type(exc).__name__,
            duration_ms=round((monotonic() - started) * 1000),
        )
        raise
    logger.info(
        "workload_sync_completed",
        duration_ms=round((monotonic() - started) * 1000),
        last_sync_at=as_of.isoformat(),
        offerings_count=len(plans),
        entries_count=len(facts),
        fact_recalculated=len(completed),
    )
