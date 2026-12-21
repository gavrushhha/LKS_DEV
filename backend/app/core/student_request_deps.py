"""Зависимость сервиса студенческих заявок."""

from typing import Annotated

from fastapi import Depends

from app.core.access_deps import AccessClientDep
from app.core.lks_db import LksSessionDep
from app.repositories.student_requests import StudentRequestRepository
from app.services.student_requests import StudentRequestService


def get_student_request_service(session: LksSessionDep, access: AccessClientDep) -> StudentRequestService:
    """Собрать сервис из общей сессии и клиента прав."""
    return StudentRequestService(StudentRequestRepository(session), access)


StudentRequestServiceDep = Annotated[StudentRequestService, Depends(get_student_request_service)]
