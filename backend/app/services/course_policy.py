"""Серверная область дисциплин и отдельные решения Access по операциям П-3."""

from typing import Literal
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.repositories.courses import CourseArea, CourseFilters, CourseRepository
from app.schemas.courses import DocumentKind

type CourseAction = Literal["list", "history", "download", "upload"]


def course_actor(user: User) -> UUID:
    """Требовать UUID субъекта без подстановки общей dev-личности."""
    try:
        actor = UUID(user.id)
        if not actor.int:
            raise ValueError
        return actor
    except (ValueError, TypeError, AttributeError) as exc:
        raise ApiError(503, "authentication_unavailable", "Личность не подтверждена") from exc


def course_area(user: User, action: CourseAction) -> CourseArea:
    """Сначала отобрать роли для действия, затем применить область каждой роли."""
    actor = course_actor(user)
    teacher = "teacher" in user.roles
    student = action == "list" and "student" in user.roles
    manager = "methodist" in user.roles or (action != "upload" and "admin" in user.roles)
    if not (teacher or student or manager):
        raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине")
    return CourseArea(
        teacher=actor if teacher else None,
        student=actor if student else None,
        groups=user.managed_group_ids if manager else (),
        offerings=user.managed_offering_ids if manager else (),
    )


class CoursePolicy:
    """Применять P01–P04 к актуальным связям БД и точным разрешениям Access."""

    def __init__(self, repository: CourseRepository, access: AccessClient) -> None:
        """Принять репозиторий запроса и общий клиент ресурсных разрешений."""
        self._repository = repository
        self._access = access

    async def scope(
        self,
        user: User,
        action: CourseAction,
        kind: DocumentKind | None = None,
        *,
        filters: CourseFilters,
        fresh: bool = False,
        max_results: int | None = None,
    ) -> frozenset[UUID]:
        """Проверять конкретный документ адресно, а список до заполнения нужной страницы."""
        area = course_area(user, action)
        grant = "course_list" if action == "list" else f"{kind}_{action}"
        fresh = fresh or area.student is not None or action in {"download", "upload"}
        allowed: set[UUID] = set()
        groups: dict[str, bool] = {}
        candidates = await self._repository.candidates(area, filters)
        for offering_id, group in candidates:
            if group not in groups:
                groups[group] = await self._access.has_access(user.id, "group", group, grant, fresh=fresh)
            if groups[group] and await self._access.has_access(
                user.id, "offering", str(offering_id), grant, fresh=fresh
            ):
                allowed.add(offering_id)
                if max_results is not None and len(allowed) >= max_results:
                    break
        # Пока ожидали Access, импорт мог снять назначение. Для списка
        # серверная область проверяется повторно в запросе самой страницы.
        if allowed and filters.offering_id is not None:
            if await self._repository.candidates(area, filters) != candidates:
                return frozenset()
        return frozenset(allowed)
