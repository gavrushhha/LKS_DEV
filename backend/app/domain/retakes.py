"""Состояния и допустимые переходы попытки пересдачи."""

from enum import StrEnum

from app.core.errors import ApiError


class RetakeState(StrEnum):
    """Стадия отдельной попытки пересдачи."""

    SCHEDULED = "scheduled"
    IN_PROGRESS = "in_progress"
    PASSED = "passed"
    FAILED = "failed"


def require_retake_transition(current: RetakeState | None, target: RetakeState) -> None:
    """Проверить переход без восстановления неизвестного состояния по дате."""
    if current is None:
        raise ApiError(503, "retake_state_unavailable", "Состояние попытки не подтверждено")
    allowed = {
        RetakeState.SCHEDULED: {RetakeState.IN_PROGRESS},
        RetakeState.IN_PROGRESS: {RetakeState.PASSED, RetakeState.FAILED},
    }
    if target not in allowed.get(current, set()):
        raise ApiError(422, "invalid_retake_transition", "Недопустимый переход состояния пересдачи")
