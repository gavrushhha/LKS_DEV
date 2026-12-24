"""Периодическая синхронизация состава академических групп с журналом ЛКС."""

import asyncio

from sqlalchemy import Uuid, any_, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.logging import get_logger
from app.models.journal import JournalStudent, StudentRosterLink
from app.source.tandem.client import TandemClient
from app.source.tandem.student_roster import InvalidRoster, read_roster

logger = get_logger(__name__)


async def sync_student_roster(session: AsyncSession, client: TandemClient) -> int | None:
    """Применить полный снимок в текущей транзакции либо пропустить занятый цикл."""
    acquired = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended('lks.student_roster', 0))")
    )
    if not acquired:
        return None
    # Проверка схемы до обращения к источнику нужна при одновременном старте API и миграций.
    links = await session.scalars(select(StudentRosterLink))
    managed = {link.student_id: link.source_id for link in links}
    owners = {value: key for key, value in managed.items()}
    roster = await read_roster(client)
    if managed and managed.keys().isdisjoint(roster):
        raise InvalidRoster
    for key, entry in roster.items():
        if managed.get(key, entry.source_id) != entry.source_id or owners.get(entry.source_id, key) != key:
            raise InvalidRoster

    active = {key for key, entry in roster.items() if entry.group_id is not None}
    # При первом импорте старая строка журнала может уже относиться к отчисленной роли.
    candidates = roster.keys() | managed.keys()
    existing = await session.scalars(
        select(JournalStudent)
        .where(JournalStudent.id == any_(literal(list(candidates), type_=ARRAY(Uuid()))))
        .order_by(JournalStudent.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    students = {student.id: student for student in existing}
    keys = active | students.keys()
    # События собственных операций вызывающего не должны быть подавлены вместе с импортом.
    capture = await session.scalar(text("SELECT current_setting('lks.tandem_capture', true)"))
    await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
    for key in keys:
        if key not in active:
            students[key].group_id = None
            continue
        entry = roster[key]
        if entry.name is None:
            raise InvalidRoster
        student = students.get(key)
        if student is None:
            session.add(JournalStudent(id=key, group_id=entry.group_id, name=entry.name))
        else:
            student.name = entry.name
            student.group_id = entry.group_id
    await session.flush()
    session.add_all(
        StudentRosterLink(student_id=key, source_id=roster[key].source_id) for key in keys - managed.keys()
    )
    await session.flush()
    await session.execute(
        text("SELECT set_config('lks.tandem_capture', :value, true)"), {"value": capture or ""}
    )
    return len(active)


async def maintain_student_roster(sessions: async_sessionmaker[AsyncSession], client: TandemClient) -> None:
    """Обновить группы при запуске и повторять попытки до остановки API."""
    while True:
        try:
            async with sessions.begin() as session:
                count = await sync_student_roster(session, client)
            if count is not None:
                logger.info("student_roster_synced", active_count=count)
        except Exception as exc:
            # Тексты ошибок драйвера могут включать строки источника или параметры подключения.
            logger.warning("student_roster_sync_failed", error_type=type(exc).__name__)
        await asyncio.sleep(settings.student_roster_sync_interval_seconds)
