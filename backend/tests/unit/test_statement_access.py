"""Проверки области доступа к ведомостям по ролям."""

from uuid import uuid4

import pytest

from app.core.deps import User
from app.core.statement_access import statement_read_scope


@pytest.mark.parametrize("role", ["student", "parent", "unknown"])
def test_unpermitted_roles_cannot_use_supplied_links(role: str) -> None:
    """Не предоставлять доступ только по переданным идентификаторам."""
    user = User(id="user", login="user", roles=(role,))
    scope = statement_read_scope(user, teacher_id=uuid4(), curated_group_ids=("group",))
    assert not scope.all_offerings
    assert scope.teacher_id is None
    assert not scope.group_ids


@pytest.mark.parametrize("role", ["admin", "methodist"])
def test_office_roles_can_read_all(role: str) -> None:
    """Разрешить методисту и администратору чтение всех ведомостей."""
    assert statement_read_scope(User(id="user", login="user", roles=(role,))).all_offerings


def test_teacher_and_curator_scopes_are_combined() -> None:
    """Объединить подтверждённые дисциплины и группы при нескольких ролях."""
    teacher_id = uuid4()
    user = User(id="user", login="user", roles=("student", "teacher", "curator"))
    scope = statement_read_scope(user, teacher_id=teacher_id, curated_group_ids=("g1", "g2"))
    assert scope.teacher_id == teacher_id
    assert scope.group_ids == ("g1", "g2")
    assert not scope.all_offerings


def test_roles_do_not_grant_unverified_relationships() -> None:
    """Без подтверждённых связей преподаватель и куратор не получают ведомости."""
    user = User(id="user", login="user", roles=("teacher", "curator"))
    scope = statement_read_scope(user)
    assert scope.teacher_id is None
    assert not scope.group_ids
