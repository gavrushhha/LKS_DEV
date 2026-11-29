"""Зависимости локального режима расписания Т3.1."""

from typing import cast

from fastapi import Request

from app.core.config import settings
from app.services.schedule_service import ScheduleService


async def get_schedule_service(request: Request) -> ScheduleService | None:
    """Получить сервис заглушки, разрешённый только при явном включении в dev."""
    if settings.app_env != "dev" or not settings.schedule_mock_enabled:
        return None
    service = getattr(request.app.state, "schedule_service", None)
    if service is None:
        return None
    return cast(ScheduleService, service)
