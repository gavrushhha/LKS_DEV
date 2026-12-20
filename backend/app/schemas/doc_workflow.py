"""Контракты последовательного согласования документа преподавателя."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.teacher_docs import DocStatus

ApprovalTaskStatus = Literal["pending", "approved", "rejected"]


class RouteStepCreate(BaseModel):
    """Единственный адресат одного шага маршрута."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    assignee_user_id: UUID | None = None
    assignee_role: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[^\u0000]+$")

    @model_validator(mode="after")
    def validate_assignee(self) -> "RouteStepCreate":
        """Потребовать пользователя или роль, исключив двойное назначение."""
        if (self.assignee_user_id is None) == (self.assignee_role is None):
            raise ValueError("Укажите ровно одного адресата: пользователя или роль")
        return self


class RouteStart(BaseModel):
    """Упорядоченный список шагов нового маршрута."""

    model_config = ConfigDict(extra="forbid")
    steps: list[RouteStepCreate] = Field(min_length=1, max_length=20)


class ApprovalTaskResult(BaseModel):
    """Задача конкретного согласующего."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    doc_id: UUID
    step_id: UUID
    assignee_user_id: UUID
    status: ApprovalTaskStatus


class ApprovalTaskList(BaseModel):
    """Страница доступных задач текущего согласующего."""

    items: list[ApprovalTaskResult]
    next_cursor: UUID | None


class RouteStepResult(BaseModel):
    """Шаг маршрута и его созданная задача."""

    id: UUID
    order: int
    assignee_role: str | None
    assignee_user_id: UUID | None
    task: ApprovalTaskResult | None


class RouteResult(BaseModel):
    """Состояние документа и последовательность согласования."""

    doc_id: UUID
    status: DocStatus
    steps: list[RouteStepResult]


class RouteStartReceipt(BaseModel):
    """Квитанция о принятии команды запуска маршрута."""

    model_config = ConfigDict(extra="forbid")
    doc_id: UUID
    route_started: Literal[True]


class TaskDecisionResult(BaseModel):
    """Результат решения текущего шага и UUID следующей задачи."""

    doc_id: UUID
    status: DocStatus
    task: ApprovalTaskResult
    next_task_id: UUID | None
