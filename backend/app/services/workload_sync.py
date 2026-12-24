"""Синхронизация полного учебного периода преподавателя."""

from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.workload import WorkloadFact, WorkloadPlan
from app.repositories.workload import lock_offerings, replace_workload
from app.source.tandem.client import TandemClient
from app.source.tandem.teaching_workload import read_teaching_workload, validate_period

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
    logger.info("workload_sync_started")
    try:
        await source.connect()
        async with session.begin():
            offerings = await lock_offerings(session, teacher_id, period_id)
            if not offerings:
                raise ApiError(404, "workload_not_found", "Нет назначений за учебный период")
            as_of = datetime.now(timezone(timedelta(minutes=settings.journal_utc_offset_minutes)))
            plans = []
            facts: list[WorkloadFact] = []
            seen = set()
            async with source.read_snapshot() as snapshot:
                await validate_period(snapshot, period_id, date_from, date_to)
                for offering, expected_part, expected_registry in offerings:
                    details, events = await read_teaching_workload(
                        snapshot,
                        teacher_id,
                        period_id,
                        offering.curriculum_unit_id,
                        offering.group_id,
                        date_from,
                        date_to,
                        as_of,
                    )
                    # У потока бывает несколько групп. Для одной группы назначение должно быть единственным.
                    key = (details.part, offering.group_id)
                    if (
                        key in seen
                        or (expected_part is not None and details.part != expected_part)
                        or (expected_registry is not None and details.registry != expected_registry)
                    ):
                        raise ApiError(503, "workload_ambiguous", "Назначение дисциплины неоднозначно")
                    seen.add(key)
                    plans.append(
                        WorkloadPlan(
                            offering_id=offering.id,
                            teacher_id=teacher_id,
                            period_id=period_id,
                            curriculum_unit_id=offering.curriculum_unit_id,
                            group_id=offering.group_id,
                            date_from=date_from,
                            date_to=date_to,
                            as_of=as_of,
                            details=details.model_dump(mode="json"),
                        )
                    )
                    facts.extend(
                        WorkloadFact(
                            offering_id=offering.id,
                            event_id=event.event_id,
                            lesson_date=event.lesson_date,
                            hours=event.hours,
                        )
                        for event in events
                    )
            await replace_workload(session, plans, facts)
    except Exception as exc:
        logger.error("workload_sync_failed", error_type=type(exc).__name__)
        raise
    logger.info("workload_sync_completed", offerings_count=len(plans), entries_count=len(facts))
