"""Последовательное согласование документа с атомарными переходами и повторами."""

from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.integrations.doc_assignees import DocAssignees
from app.models.teacher_docs import DocApprovalTask, DocAttachment, DocItem, DocRouteStep
from app.schemas.doc_workflow import (
    ApprovalTaskResult,
    RouteResult,
    RouteStart,
    RouteStartReceipt,
    RouteStepResult,
    TaskDecisionResult,
)
from app.schemas.teacher_docs import DocStatus
from app.services.teacher_docs import TeacherDocsService


class DocWorkflowService:
    """Движок линейного маршрута с блокировкой документа для всех решений."""

    def __init__(
        self, session: AsyncSession, access: AccessClient, docs: TeacherDocsService, assignees: DocAssignees
    ) -> None:
        """Принять общие ресурсы и заменяемый источник назначений."""
        self.session, self.access, self.docs, self.assignees = session, access, docs, assignees

    async def _steps(self, doc_id: UUID) -> list[DocRouteStep]:
        return list(
            await self.session.scalars(
                select(DocRouteStep).where(DocRouteStep.doc_id == doc_id).order_by(DocRouteStep.order)
            )
        )

    async def _tasks(self, doc_id: UUID) -> list[DocApprovalTask]:
        return list(
            await self.session.scalars(
                select(DocApprovalTask)
                .where(DocApprovalTask.doc_id == doc_id)
                .execution_options(populate_existing=True)
            )
        )

    async def _result(self, doc: DocItem) -> RouteResult:
        tasks = {item.step_id: item for item in await self._tasks(doc.id)}
        return RouteResult(
            doc_id=doc.id,
            status=cast(DocStatus, doc.status),
            steps=[
                RouteStepResult(
                    id=step.id,
                    order=step.order,
                    assignee_role=step.assignee_role,
                    assignee_user_id=step.resolved_user_id or step.assignee_user_id,
                    task=ApprovalTaskResult.model_validate(tasks[step.id]) if step.id in tasks else None,
                )
                for step in await self._steps(doc.id)
            ],
        )

    async def get(self, user: User, doc_id: UUID) -> RouteResult:
        """Прочитать маршрут только владельцу с действующим правом чтения."""
        actor = await self.docs._actor(user, "read")
        async with self.session.begin():
            result = await self._result(await self.docs._own(actor, doc_id, lock=True))
        return result

    async def start(self, user: User, doc_id: UUID, data: RouteStart) -> RouteResult | RouteStartReceipt:
        """Зафиксировать назначения и создать только первую задачу маршрута один раз."""
        actor = await self.docs._actor(user, "submit")
        can_read = await self.access.has_access(user.id, "teacher", str(actor), "doc_read", fresh=True)
        receipt = RouteStartReceipt(doc_id=doc_id, route_started=True)
        async with self.session.begin():
            doc = await self.docs._own(actor, doc_id, lock=True)
            steps = await self._steps(doc.id)
            tasks = await self._tasks(doc.id)
            if steps and (
                len(steps) != len(data.steps)
                or any(
                    stored.assignee_user_id != incoming.assignee_user_id
                    or stored.assignee_role != incoming.assignee_role
                    for stored, incoming in zip(steps, data.steps, strict=False)
                )
            ):
                raise ApiError(409, "doc_route_exists", "Нельзя изменить запущенный или сохранённый маршрут")
            if tasks:
                return await self._result(doc) if can_read else receipt
            if doc.status != "draft":
                raise ApiError(409, "doc_not_draft", "Запустить маршрут можно только из черновика")
            pending = await self.session.scalar(
                select(DocAttachment.id)
                .where(DocAttachment.doc_id == doc.id, DocAttachment.ready.is_(False))
                .limit(1)
            )
            if pending is not None:
                raise ApiError(
                    409, "doc_attachment_not_ready", "Подтвердите или удалите незавершённые вложения"
                )
            assigned = await self.assignees.resolve(
                actor, {step.assignee_role for step in data.steps if step.assignee_role}
            )
            users = [step.assignee_user_id or assigned[step.assignee_role or ""] for step in data.steps]
            if actor in users:
                raise ApiError(422, "doc_self_approval", "Владелец не может согласовывать свой документ")
            if not steps:
                steps = [
                    DocRouteStep(
                        id=uuid4(),
                        doc_id=doc.id,
                        order=index,
                        assignee_role=step.assignee_role,
                        assignee_user_id=step.assignee_user_id,
                    )
                    for index, step in enumerate(data.steps, 1)
                ]
                self.session.add_all(steps)
            for step, assignee in zip(steps, users, strict=True):
                step.resolved_user_id = assignee
            await self.session.flush()
            self.session.add(
                DocApprovalTask(
                    id=uuid4(),
                    doc_id=doc.id,
                    step_id=steps[0].id,
                    assignee_user_id=users[0],
                    status="pending",
                )
            )
            doc.status = "in_review"
            await self.docs._changed(doc, actor, "route_started")
            result = await self._result(doc) if can_read else receipt
        return result

    async def decide(self, user: User, task_id: UUID, *, approve: bool) -> TaskDecisionResult:
        """Принять решение только текущего согласующего и атомарно продвинуть документ."""
        actor = grade_actor_id(user)
        decision = "approved" if approve else "rejected"
        async with self.session.begin():
            assignment = (
                await self.session.execute(
                    select(DocApprovalTask.doc_id, DocApprovalTask.assignee_user_id).where(
                        DocApprovalTask.id == task_id
                    )
                )
            ).one_or_none()
            if assignment is None:
                raise ApiError(404, "doc_task_not_found", "Задача не найдена")
            doc_id, assignee_id = assignment
            if assignee_id != actor:
                raise ApiError(422, "doc_task_not_assigned", "Задача назначена другому пользователю")
            doc = await self.session.scalar(
                select(DocItem)
                .where(DocItem.id == doc_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if doc is None:
                raise ApiError(404, "doc_not_found", "Документ не найден")
            tasks = await self._tasks(doc.id)
            task = next((item for item in tasks if item.id == task_id), None)
            if task is None:
                raise ApiError(404, "doc_task_not_found", "Задача не найдена")
            if task.assignee_user_id != actor:
                raise ApiError(422, "doc_task_not_assigned", "Задача назначена другому пользователю")
            if doc.owner_teacher_id == actor:
                raise ApiError(403, "insufficient_scope", "Самосогласование запрещено")
            steps = await self._steps(doc.id)
            current = next(step for step in steps if step.id == task.step_id)
            resolved = current.resolved_user_id or current.assignee_user_id
            if resolved is not None and resolved != actor:
                raise ApiError(409, "doc_task_assignment_conflict", "Назначение задачи не соответствует шагу")
            if current.assignee_role and current.assignee_role not in user.roles:
                raise ApiError(403, "insufficient_scope", "Роль согласующего больше не подтверждена")
            action = "doc_approve" if approve else "doc_reject"
            if not await self.access.has_access(user.id, "teacher_doc", str(doc.id), action, fresh=True):
                raise ApiError(403, "insufficient_scope", "Нет права принять решение по документу")
            if task.status != "pending":
                if task.status != decision:
                    raise ApiError(409, "doc_task_decided", "По задаче уже принято другое решение")
                return TaskDecisionResult.model_validate(task.decision_result)

            completed = {item.step_id for item in tasks if item.status == "approved"}
            previous = {step.id for step in steps if step.order < current.order}
            if doc.status != "in_review" or completed != previous or len(tasks) != len(previous) + 1:
                raise ApiError(409, "doc_task_not_current", "Задача не является текущим шагом")

            task.status = decision
            following = next((step for step in steps if step.order > current.order), None)
            next_task_id = None
            if not approve:
                doc.status = "rejected"
            elif following is None:
                doc.status = "approved"
            else:
                assignee = following.resolved_user_id or following.assignee_user_id
                if assignee is None:
                    raise ApiError(409, "doc_assignee_unresolved", "Следующий согласующий не зафиксирован")
                next_task_id = uuid4()
                self.session.add(
                    DocApprovalTask(
                        id=next_task_id,
                        doc_id=doc.id,
                        step_id=following.id,
                        assignee_user_id=assignee,
                        status="pending",
                    )
                )
            result = TaskDecisionResult(
                doc_id=doc.id,
                status=cast(DocStatus, doc.status),
                task=ApprovalTaskResult.model_validate(task),
                next_task_id=next_task_id,
            )
            task.decision_result = result.model_dump(mode="json")
            await self.docs._changed(doc, actor, f"task_{decision}", task_id=task.id)
        return result
