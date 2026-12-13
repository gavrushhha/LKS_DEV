"""Полная матрица переходов отдельной попытки."""

import pytest

from app.core.errors import ApiError
from app.domain.retakes import RetakeState, require_retake_transition


@pytest.mark.parametrize("current", list(RetakeState))
@pytest.mark.parametrize("target", list(RetakeState))
def test_transition_matrix(current, target):
    """Проверить все допустимые и запрещённые пары состояний."""
    valid = {
        (RetakeState.SCHEDULED, RetakeState.IN_PROGRESS),
        (RetakeState.IN_PROGRESS, RetakeState.PASSED),
        (RetakeState.IN_PROGRESS, RetakeState.FAILED),
    }
    if (current, target) in valid:
        require_retake_transition(current, target)
    else:
        with pytest.raises(ApiError) as error:
            require_retake_transition(current, target)
        assert error.value.status_code == 422


@pytest.mark.parametrize("target", list(RetakeState))
def test_uninitialized_attempt_starts_with_scheduling(target):
    """Назначить первую локальную стадию явным действием УО."""
    if target == RetakeState.SCHEDULED:
        require_retake_transition(None, target)
    else:
        with pytest.raises(ApiError) as error:
            require_retake_transition(None, target)
        assert error.value.status_code == 422
