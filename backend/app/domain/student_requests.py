"""Правила жизненного цикла студенческих заявок."""

from enum import StrEnum


class RequestStatus(StrEnum):
    """Состояния заявки от черновика до выдачи результата."""

    DRAFT = "draft"
    ACCEPTED = "accepted"
    IN_PROGRESS = "in_progress"
    READY = "ready"
    ISSUED = "issued"


NEXT_STATUS: dict[RequestStatus, RequestStatus] = {
    RequestStatus.DRAFT: RequestStatus.ACCEPTED,
    RequestStatus.ACCEPTED: RequestStatus.IN_PROGRESS,
    RequestStatus.IN_PROGRESS: RequestStatus.READY,
    RequestStatus.READY: RequestStatus.ISSUED,
}


def can_transition(current: RequestStatus, target: RequestStatus) -> bool:
    """Проверить переход без предоставления права на его выполнение."""
    return NEXT_STATUS.get(current) == target
