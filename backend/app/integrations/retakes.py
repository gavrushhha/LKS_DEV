"""Граница подтверждённой передачи перехода попытки в мастер-систему."""

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.gradebook import RetakeHistory
from app.schemas.retakes import RetakeTransition


class RetakeTransitionDelivery(Protocol):
    """Запись подтверждённой команды шины в текущую транзакцию."""

    async def enqueue(self, session: AsyncSession, attempt: RetakeHistory, change: RetakeTransition) -> None:
        """Сохранить команду доставки с внешней идентичностью либо отклонить переход."""
        ...


class UnconfiguredRetakeDelivery:
    """Закрытая граница до получения контракта переходов НСИ."""

    async def enqueue(self, session: AsyncSession, attempt: RetakeHistory, change: RetakeTransition) -> None:
        """Сообщить об отсутствии подтверждённого маршрута изменения попытки."""
        raise ApiError(
            503, "retake_delivery_unavailable", "Контракт передачи состояния пересдачи не настроен"
        )
