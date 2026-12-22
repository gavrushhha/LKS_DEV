"""Чтение входящих задач согласующего с фильтрацией прав до пагинации."""

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User, grade_actor_id
from app.integrations.access import AccessClient
from app.models.teacher_docs import DocApprovalTask, DocRouteStep
from app.schemas.doc_workflow import ApprovalTaskList, ApprovalTaskResult, ApprovalTaskStatus


class DocTasksService:
    """Список только назначенных пользователю и разрешённых ему задач."""

    def __init__(self, session: AsyncSession, access: AccessClient) -> None:
        """Принять сессию общего пула и источник ресурсных прав."""
        self.session, self.access = session, access

    async def list(
        self, user: User, status: ApprovalTaskStatus, limit: int, cursor: UUID | None
    ) -> ApprovalTaskList:
        """Собрать страницу доступных задач, не раскрывая скрытые строки и их число."""
        actor = grade_actor_id(user)
        query = (
            select(DocApprovalTask)
            .join(
                DocRouteStep,
                (DocApprovalTask.step_id == DocRouteStep.id)
                & (DocApprovalTask.doc_id == DocRouteStep.doc_id),
            )
            .where(
                DocApprovalTask.assignee_user_id == actor,
                DocApprovalTask.status == status,
                or_(DocRouteStep.assignee_role.is_(None), DocRouteStep.assignee_role.in_(user.roles)),
            )
            .order_by(DocApprovalTask.id)
        )
        items: list[ApprovalTaskResult] = []
        allowed: dict[UUID, bool] = {}
        batch_size = max(100, limit + 1)
        while True:
            page = query.where(DocApprovalTask.id > cursor) if cursor is not None else query
            tasks = list(await self.session.scalars(page.limit(batch_size)))
            for task in tasks:
                # Одно актуальное решение на документ в пределах этого HTTP-запроса.
                if task.doc_id not in allowed:
                    allowed[task.doc_id] = await self.access.has_access(
                        user.id, "teacher_doc", str(task.doc_id), "doc_task_read", fresh=True
                    )
                if allowed[task.doc_id]:
                    items.append(ApprovalTaskResult.model_validate(task))
                    if len(items) > limit:
                        return ApprovalTaskList(items=items[:limit], next_cursor=items[limit - 1].id)
            if len(tasks) < batch_size:
                return ApprovalTaskList(items=items, next_cursor=None)
            cursor = tasks[-1].id
