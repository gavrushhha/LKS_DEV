"""Область чтения журнала из доверенного контекста пользователя."""

from dataclasses import dataclass
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError


@dataclass(frozen=True)
class JournalScope:
    unrestricted: bool
    teacher_id: UUID | None
    group_ids: frozenset[str]

    def allows(self, teacher_id: UUID, group_id: str) -> bool:
        return self.unrestricted or teacher_id == self.teacher_id or group_id in self.group_ids


def journal_read_scope(user: User) -> JournalScope:
    roles = set(user.roles)
    if roles & {"admin", "methodist"}:
        return JournalScope(True, None, frozenset())
    if not roles & {"student", "teacher", "curator", "parent"}:
        raise ApiError(403, "insufficient_scope", "Нет доступа к журналу")
    groups = set(user.schedule_group_ids) if roles & {"student", "curator"} else set()
    if "parent" in roles and user.schedule_child_ids:
        groups.update(user.journal_child_group_ids)
    teacher_id = None
    if "teacher" in roles:
        try:
            teacher_id = UUID(user.id)
        except ValueError:
            pass
    return JournalScope(False, teacher_id, frozenset(groups))
