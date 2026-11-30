"""Права расписания из доверенного контекста пользователя (не из query/JWT payload)."""

from app.core.deps import User
from app.core.errors import ApiError
from app.schemas.schedule import ScheduleEntry


def unrestricted(user: User) -> bool:
    """Методист и администратор имеют общую область чтения."""
    return bool({"methodist", "admin"}.intersection(user.roles))


def authorize_schedule(
    user: User, group_id: str | None, teacher_id: str | None, student_id: str | None
) -> None:
    """Потребовать ограничивающий фильтр, подтверждённый сервером."""
    if unrestricted(user):
        return
    if student_id is not None:
        if "parent" in user.roles and student_id in user.schedule_child_ids:
            return
        raise ApiError(403, "insufficient_scope", "Нет доступа к личному расписанию студента")
    if {"student", "curator"}.intersection(user.roles) and group_id in user.schedule_group_ids:
        return
    if (
        "teacher" in user.roles
        and user.schedule_teacher_id is not None
        and teacher_id == user.schedule_teacher_id
    ):
        return
    raise ApiError(403, "insufficient_scope", "Расписание вне разрешённой области пользователя")


def can_read_entry(user: User, entry: ScheduleEntry) -> bool:
    """Проверить карточку после чтения, в том числе после попадания в общий кэш."""
    return (
        unrestricted(user)
        or (
            bool({"student", "curator"}.intersection(user.roles))
            and entry.group is not None
            and entry.group.id in user.schedule_group_ids
        )
        or (
            "teacher" in user.roles
            and entry.teacher is not None
            and entry.teacher.id == user.schedule_teacher_id
        )
    )
