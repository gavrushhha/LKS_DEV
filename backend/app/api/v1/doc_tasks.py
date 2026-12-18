"""Список собственных входящих задач согласующего."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.api.v1.teacher_docs import _no_store
from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.schemas.doc_workflow import ApprovalTaskList, ApprovalTaskStatus
from app.services.doc_tasks import DocTasksService

router = APIRouter(
    prefix="/teacher-docs/tasks",
    tags=["Teacher documents"],
    dependencies=[Depends(_no_store)],
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректные параметры списка"),
            (401, "Требуется аутентификация"),
            (503, "Источник данных или проверка прав недоступны"),
        )
    },
)


def get_doc_tasks_service(session: LksSessionDep, access: AccessClientDep) -> DocTasksService:
    """Собрать сервис списка из общих зависимостей запроса."""
    return DocTasksService(session, access)


@router.get("", operation_id="listTeacherDocTasks", summary="Получить свои задачи согласования")
async def listing(
    user: CurrentUser,
    service: Annotated[DocTasksService, Depends(get_doc_tasks_service)],
    status: ApprovalTaskStatus = "pending",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: UUID | None = None,
) -> ApprovalTaskList:
    """Получить страницу доступных задач только текущего согласующего."""
    return await service.list(user, status, limit, cursor)
