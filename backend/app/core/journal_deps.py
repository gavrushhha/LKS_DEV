"""Зависимости сервиса журнала."""

from typing import Annotated

from fastapi import Depends

from app.core.access_deps import AccessClientDep
from app.core.lks_db import LksSessionDep
from app.repositories.attendance_repository import AttendanceRepository
from app.repositories.journal_history import JournalHistoryRepository
from app.repositories.journal_repository import JournalRepository
from app.services.attendance_service import AttendanceService
from app.services.journal_access import JournalAccess
from app.services.journal_history import JournalHistoryService
from app.services.journal_service import JournalService


async def get_journal_service(session: LksSessionDep, access: AccessClientDep) -> JournalService:
    """Создать сервис с сессией общего пула ЛКС."""
    return JournalService(JournalRepository(session, access), JournalAccess(session, access))


JournalServiceDep = Annotated[JournalService, Depends(get_journal_service)]


async def get_attendance_service(session: LksSessionDep, access: AccessClientDep) -> AttendanceService:
    """Создать сервис посещаемости с сессией общего пула ЛКС."""
    return AttendanceService(AttendanceRepository(session, access), access, JournalAccess(session, access))


AttendanceServiceDep = Annotated[AttendanceService, Depends(get_attendance_service)]


async def get_journal_history_service(
    session: LksSessionDep, access: AccessClientDep
) -> JournalHistoryService:
    """Создать чтение истории с общими сессией и ресурсной авторизацией."""
    return JournalHistoryService(JournalHistoryRepository(session), JournalAccess(session, access))


JournalHistoryServiceDep = Annotated[JournalHistoryService, Depends(get_journal_history_service)]
