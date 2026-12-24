"""Демонстрационный период нагрузки в локальной БД разработки."""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.lks_db import create_lks_engine
from app.models.courses import DisciplineOffering
from app.models.journal import Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.models.workload import WorkloadFact, WorkloadSnapshot
from app.repositories.workload import replace_workload, start_workload_sync
from app.schemas.workload import WorkloadDetails, WorkloadItem, WorkloadRate
from scripts._common import validate_lks_write_dsn

TEACHER = UUID("00000000-0000-4000-8000-000000000001")
PERIOD = UUID("00000000-0000-4000-8000-000000000002")
OFFERING = UUID("00000000-0000-4000-8000-000000000003")
REGISTRY = UUID("00000000-0000-4000-8000-000000000004")
PART = UUID("00000000-0000-4000-8000-000000000005")
GROUP = "9223372036854775800"


async def seed(session: AsyncSession) -> None:
    """Создать демонстрационный снимок, отказавшись от замещения чужих назначений."""
    await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
    if await session.get(Offering, OFFERING) is None:
        session.add(ScheduleGroup(source_id=GROUP, title="Демонстрационная группа"))
        await session.flush()
        session.add(
            Offering(
                id=OFFERING, teacher_id=TEACHER, period_id=PERIOD, group_id=GROUP, curriculum_unit_id=REGISTRY
            )
        )
        await session.flush()
        session.add(
            DisciplineOffering(
                offering_id=OFFERING,
                registry_id=REGISTRY,
                part_id=PART,
                title="Демонстрационная дисциплина",
                active=True,
            )
        )
        await session.flush()
    scope = await start_workload_sync(session, TEACHER, PERIOD)
    if len(scope) != 1 or (
        scope[0].id,
        scope[0].registry_id,
        scope[0].part_id,
        scope[0].group_id,
        scope[0].curriculum_unit_id,
    ) != (OFFERING, REGISTRY, PART, GROUP, REGISTRY):
        raise ValueError("Область демо-периода занята")
    details = WorkloadDetails(
        source="demo",
        part=PART,
        registry=REGISTRY,
        items={1: 400},
        links={1: WorkloadItem(work_type="lecture", assignment=1, payments=[])},
        rates={1: WorkloadRate(staff_rate=Decimal("0.5"), period_fraction=Decimal("1"))},
        supplements={},
    )
    snapshot = WorkloadSnapshot(
        offering_id=OFFERING,
        binding_revision=scope[0].binding_revision,
        group_id=GROUP,
        teacher_id=TEACHER,
        period_id=PERIOD,
        curriculum_unit_id=REGISTRY,
        date_from=date(2026, 9, 1),
        date_to=date(2026, 12, 31),
        as_of=datetime.now(UTC),
        details=details.model_dump(mode="json", exclude_unset=True),
        cursor=1,
    )
    fact = WorkloadFact(
        offering_id=OFFERING,
        teacher_id=TEACHER,
        period_id=PERIOD,
        source="manual",
        event_id="demo-1",
        lesson_date=date(2026, 9, 3),
        hours=2,
        work_type="lecture",
    )
    await replace_workload(session, scope, [snapshot], [fact], source="demo")


async def run() -> None:
    """Проверить локальную БД и опубликовать демо-период за одну транзакцию."""
    dsn = validate_lks_write_dsn(settings.lks_db_dsn.get_secret_value())
    url = make_url(dsn)
    if settings.app_env != "dev" or url.host not in {"localhost", "127.0.0.1", "::1"} or url.query:
        raise ValueError
    engine = create_lks_engine(dsn)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await seed(session)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (ValueError, OSError, SQLAlchemyError):
        raise SystemExit("Не удалось создать демо-период. Проверьте локальную БД и её миграции.") from None
