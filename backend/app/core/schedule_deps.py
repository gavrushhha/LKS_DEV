"""Зависимости чтения расписания из БД ЛКС либо локальной заглушки."""

from typing import cast

from fastapi import Request

from app.core.config import settings
from app.services.bell_schedule_service import BellScheduleService
from app.services.schedule_service import ScheduleService


async def get_schedule_service(request: Request) -> ScheduleService | None:
    """Получить общий сервис; запретить использование заглушки вне dev."""
    if settings.schedule_mock_enabled and settings.app_env != "dev":
        return None
    service = getattr(request.app.state, "schedule_service", None)
    if service is None:
        return None
    return cast(ScheduleService, service)


async def get_bell_schedule_service(request: Request) -> BellScheduleService | None:
    """Получить сервис времени пар; запретить dev-заглушку вне dev."""
    if settings.schedule_mock_enabled and settings.app_env != "dev":
        return None
    return cast(BellScheduleService | None, getattr(request.app.state, "bell_schedule_service", None))
