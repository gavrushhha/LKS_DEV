"""Права чтения ведомостей по подтверждённым связям пользователя."""

from collections.abc import Iterable
from uuid import UUID

from app.core.deps import User
from app.repositories.statement_repository import StatementReadScope


def statement_read_scope(
    user: User,
    *,
    teacher_id: UUID | None = None,
    curated_group_ids: Iterable[str] = (),
) -> StatementReadScope:
    """Определить область чтения по ролям и проверенным связям с дисциплинами и группами."""
    roles = set(user.roles)
    if roles.intersection({"admin", "methodist"}):
        return StatementReadScope(all_offerings=True)
    return StatementReadScope(
        teacher_id=teacher_id if "teacher" in roles else None,
        group_ids=tuple(curated_group_ids) if "curator" in roles else (),
    )
