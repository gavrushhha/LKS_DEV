"""Сборка зависимостей дисциплин без неявных разрешений по ролям журнала."""

from typing import Annotated

from fastapi import Depends, Request

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.lks_db import LksSessionDep
from app.repositories.courses import CourseRepository
from app.services.courses import CoursePolicy, CourseService


def get_course_policy() -> CoursePolicy:
    """Оставить операции недоступными до определения точных правил в матрице прав."""
    raise ApiError(503, "course_policy_unavailable", "Проверка прав на дисциплины не настроена")


def get_course_service(
    request: Request,
    user: CurrentUser,
    policy: Annotated[CoursePolicy, Depends(get_course_policy)],
    session: LksSessionDep,
) -> CourseService:
    """Собрать сервис для аутентифицированного пользователя."""
    return CourseService(
        user, policy, CourseRepository(session), getattr(request.app.state, "course_files", None)
    )


CourseServiceDep = Annotated[CourseService, Depends(get_course_service)]
