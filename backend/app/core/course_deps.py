"""Сборка зависимостей дисциплин без неявных разрешений по ролям журнала."""

from typing import Annotated

from fastapi import Depends, Request

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.lks_db import LksSessionDep
from app.repositories.courses import CourseRepository
from app.services.course_policy import CoursePolicy
from app.services.courses import CourseService


def get_course_policy(access: AccessClientDep, session: LksSessionDep) -> CoursePolicy:
    """Использовать общий клиент прав и ту же транзакцию, что и публикация."""
    return CoursePolicy(CourseRepository(session), access)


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
