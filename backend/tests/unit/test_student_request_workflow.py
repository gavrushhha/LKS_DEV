"""Проверка допустимых переходов студенческой заявки."""

import pytest

from app.domain.student_requests import RequestStatus, can_transition


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (RequestStatus.DRAFT, RequestStatus.ACCEPTED),
        (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS),
        (RequestStatus.IN_PROGRESS, RequestStatus.READY),
        (RequestStatus.READY, RequestStatus.ISSUED),
    ],
)
def test_forward_transition(current: RequestStatus, target: RequestStatus) -> None:
    assert can_transition(current, target)


@pytest.mark.parametrize("current", list(RequestStatus))
@pytest.mark.parametrize("target", list(RequestStatus))
def test_only_next_transition_is_allowed(current: RequestStatus, target: RequestStatus) -> None:
    statuses = list(RequestStatus)
    expected = statuses.index(target) == statuses.index(current) + 1
    assert can_transition(current, target) is expected
