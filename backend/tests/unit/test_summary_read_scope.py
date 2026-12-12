"""Проверки границы доверенного контекста перед чтением учебных данных."""

from uuid import uuid4

import pytest

from app.core.deps import User
from app.core.errors import ApiError
from app.services.journal_read_access import journal_read_scope


@pytest.mark.parametrize(
    ("user", "status"),
    [
        (User("unknown", "test", ()), 403),
        (User("unknown", "test", ("unrecognized",)), 403),
        (User("unknown", "test", ("student",)), 503),
        (User("unknown", "test", ("teacher",)), 503),
        (User(str(uuid4()), "test", ("parent",), schedule_child_ids=("unknown",)), 503),
        (User(str(uuid4()), "test", ("parent",), journal_child_group_ids=("101",)), 403),
        (User(str(uuid4()), "test", ("curator",)), 403),
    ],
)
def test_context_never_falls_back_to_unrestricted(user, status):
    """Отклонить отсутствующие либо непредставимые доверенные учебные связи."""
    with pytest.raises(ApiError) as error:
        journal_read_scope(user)
    assert error.value.status_code == status


def test_student_group_is_not_a_full_group_grant():
    """Не выдавать студенту все строки своей группы из его членства."""
    identifier = uuid4()
    scope = journal_read_scope(User(str(identifier), "test", ("student",), schedule_group_ids=("101",)))
    assert scope.student_ids == {identifier}
    assert not scope.group_ids and not scope.unrestricted and scope.teacher_id is None
