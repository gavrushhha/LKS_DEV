"""Проверки Т2 на отдельной тестовой базе PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.schedule_dictionary import ScheduleGroup
from app.models.schedule_snapshot import ActiveScheduleSnapshot, ScheduleSnapshot
from app.services.schedule_dictionary import sync_dictionary_page
from app.services.snapshot_sync import sync_all_schedule_snapshot
from app.source.tandem.dictionary_reader import Group
from scripts import refresh_schedule, sync_all_schedule, sync_dictionaries, sync_schedule
from scripts.refresh_schedule import delete_old_snapshots


@pytest.mark.parametrize("database", ["", "unisirius", "nsisirius", "UNISIRIUS"])
def test_scripts_reject_tandem_target(monkeypatch: pytest.MonkeyPatch, database: str) -> None:
    """Скрипты отказываются записывать в базы Тандема до открытия соединения."""
    dsn = "" if not database else f"postgresql+asyncpg://user@localhost/{database}"
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
    calls = (
        lambda: sync_all_schedule._sync(),
        lambda: sync_dictionaries._sync(),
        lambda: sync_schedule._sync("group", 1, date(2026, 12, 7), date(2026, 12, 7)),
        lambda: refresh_schedule.refresh_schedule_once(),
    )
    for call in calls:
        with pytest.raises(ValueError):
            asyncio.run(call())


@pytest.mark.integration
def test_migrations_and_sync_on_postgres() -> None:
    """Миграции, PostgreSQL upsert, публикация и очистка неактивного снимка."""
    dsn = os.getenv("LKS_T2_TEST_DSN") or (
        os.getenv("LKS_DB_DSN") if os.getenv("LKS_RUN_INTEGRATION") == "1" else ""
    )
    if not dsn:
        pytest.skip("Укажите LKS_T2_TEST_DSN или LKS_RUN_INTEGRATION=1 с LKS_DB_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or (url.database or "").lower() in {"unisirius", "nsisirius"}:
        pytest.fail("Тест разрешён только для отдельной PostgreSQL БД ЛКС")
    env = os.environ.copy()
    env["LKS_DB_DSN"] = dsn
    backend_dir = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=backend_dir, env=env, check=True)

    async def check() -> None:
        engine = create_async_engine(dsn)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            reader = AsyncMock()
            reader.groups_page.return_value = [
                Group(id="1", title="before", short_title=None, archived=False)
            ]
            async with sessions() as session:
                await sync_dictionary_page(reader, session, "group")
                reader.groups_page.return_value = [
                    Group(id="1", title="after", short_title=None, archived=False)
                ]
                await sync_dictionary_page(reader, session, "group")
                group = await session.get(ScheduleGroup, "1")
                assert group is not None and group.title == "after"
                await session.rollback()
            row = {
                "id": 1,
                "date_p": date(2026, 12, 7),
                "bellentrynumber_p": 1,
                "starttime_p": 525,
                "endtime_p": 605,
                "sysupdatedate_p": None,
                "activity_p": None,
                "place_p": None,
                "pps_p": None,
                "students_p": None,
                "teacher_ids": [],
                "room_ids": [],
                "study_group_ids": [],
                "discipline_ids": [],
                "academic_group_ids": [],
                "week_alternation_codes": [],
                "lesson_type_codes": [],
            }
            source = AsyncMock()
            source.fetch_all_consistent_page.return_value = ([row], "1:2:")
            day = date(2026, 12, 7)
            day_scope = f"all:{day.isoformat()}:{day.isoformat()}"
            stuck_loading_id = uuid4()
            async with sessions() as session:
                first = await sync_all_schedule_snapshot(source, session, day, day)
                second = await sync_all_schedule_snapshot(source, session, day, day)
                async with session.begin():
                    old = await session.get(ScheduleSnapshot, UUID(first))
                    assert old is not None
                    old.completed_at = datetime.now(UTC) - timedelta(days=8)
                    session.add(
                        ScheduleSnapshot(
                            id=stuck_loading_id,
                            scope=day_scope,
                            status="loading",
                            started_at=datetime.now(UTC) - timedelta(days=8),
                        )
                    )
                async with session.begin():
                    await delete_old_snapshots(session, datetime.now(UTC) - timedelta(days=7))
                assert await session.get(ScheduleSnapshot, UUID(first)) is None
                assert await session.get(ScheduleSnapshot, stuck_loading_id) is None
                assert await session.get(ScheduleSnapshot, UUID(second)) is not None
                assert await session.scalar(
                    select(ActiveScheduleSnapshot.snapshot_id).where(
                        ActiveScheduleSnapshot.scope == day_scope
                    )
                ) == UUID(second)
            concurrent_day = date(2026, 12, 8)
            concurrent_scope = f"all:{concurrent_day.isoformat()}:{concurrent_day.isoformat()}"
            concurrent_source = AsyncMock()
            concurrent_source.fetch_all_consistent_page.return_value = (
                [{**row, "date_p": concurrent_day}],
                "1:2:",
            )

            async def publish() -> str:
                async with sessions() as session:
                    return await sync_all_schedule_snapshot(
                        concurrent_source, session, concurrent_day, concurrent_day
                    )

            published = await asyncio.gather(publish(), publish())
            assert len(set(published)) == 2
            async with sessions() as session:
                active_concurrent = await session.scalar(
                    select(ActiveScheduleSnapshot.snapshot_id).where(
                        ActiveScheduleSnapshot.scope == concurrent_scope
                    )
                )
                assert active_concurrent in {UUID(item) for item in published}
        finally:
            await engine.dispose()

    asyncio.run(check())
