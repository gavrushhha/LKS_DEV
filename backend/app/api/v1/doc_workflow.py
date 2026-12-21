"""Запуск маршрута и решения согласующих документа преподавателя."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from app.api.v1.teacher_docs import ServiceDep, _no_store
from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.integrations.doc_assignees import DocAssignees, get_doc_assignees
from app.schemas.doc_workflow import RouteResult, RouteStart, RouteStartReceipt, TaskDecisionResult
from app.services.doc_workflow import DocWorkflowService

router = APIRouter(
    prefix="/teacher-docs",
    tags=["Teacher documents"],
    dependencies=[Depends(_no_store)],
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректный маршрут"),
            (401, "Требуется аутентификация"),
            (403, "Нет прав на операцию"),
            (404, "Документ или задача не найдены"),
            (409, "Состояние не допускает операцию"),
            (422, "Задача назначена другому пользователю или указан сам согласующий"),
            (503, "Проверка прав или назначений недоступна"),
        )
    },
)


def get_doc_workflow(
    session: LksSessionDep,
    access: AccessClientDep,
    docs: ServiceDep,
    assignees: Annotated[DocAssignees, Depends(get_doc_assignees)],
) -> DocWorkflowService:
    """Собрать движок из общих зависимостей запроса."""
    return DocWorkflowService(session, access, docs, assignees)


WorkflowDep = Annotated[DocWorkflowService, Depends(get_doc_workflow)]


@router.post(
    "/{doc_id}/route", operation_id="startTeacherDocRoute", summary="Запустить согласование своего документа"
)
async def start(
    doc_id: UUID, data: RouteStart, user: CurrentUser, service: WorkflowDep
) -> RouteResult | RouteStartReceipt:
    """Запустить или подтвердить запуск маршрута, возвращая его состояние только с правом чтения."""
    return await service.start(user, doc_id, data)


@router.get(
    "/{doc_id}/route", operation_id="getTeacherDocRoute", summary="Прочитать маршрут своего документа"
)
async def route(doc_id: UUID, user: CurrentUser, service: WorkflowDep) -> RouteResult:
    """Прочитать последовательность шагов и созданные задачи владельцу."""
    return await service.get(user, doc_id)


@router.post(
    "/tasks/{task_id}/approve", operation_id="approveTeacherDocTask", summary="Одобрить текущий шаг документа"
)
async def approve(task_id: UUID, user: CurrentUser, service: WorkflowDep) -> TaskDecisionResult:
    """Зафиксировать одобрение назначенного согласующего и перейти к следующему шагу."""
    return await service.decide(user, task_id, approve=True)


@router.post(
    "/tasks/{task_id}/reject", operation_id="rejectTeacherDocTask", summary="Отклонить текущий шаг документа"
)
async def reject(task_id: UUID, user: CurrentUser, service: WorkflowDep) -> TaskDecisionResult:
    """Зафиксировать отказ согласующего и завершить документ отклонением."""
    return await service.decide(user, task_id, approve=False)
