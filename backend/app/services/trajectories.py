"""Создание назначений, согласование и чтение учебного прогресса."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import CURRICULUM_TRAJECTORY_ASSIGNED, CURRICULUM_TRAJECTORY_TRANSITIONED
from app.models.curriculum import PlanItem, TopicProgress, TrajectoryAssignment, TrajectoryTransition
from app.repositories.curriculum import require_item, require_plan, selected_item_ids
from app.schemas.curriculum import (
    CreateTrajectory,
    TopicProgressView,
    TrajectoryHistoryView,
    TrajectoryProgressView,
    TrajectoryStatus,
    TrajectoryView,
)

_NEXT_STATES: dict[str, frozenset[TrajectoryStatus]] = {
    "draft": frozenset({"proposed"}),
    "proposed": frozenset({"accepted", "rejected"}),
    "accepted": frozenset({"active"}),
    "rejected": frozenset(),
    "active": frozenset({"closed"}),
    "closed": frozenset(),
}


async def _history(session: AsyncSession, assignment_id: UUID) -> list[TrajectoryHistoryView]:
    entries = await session.scalars(
        select(TrajectoryTransition)
        .where(TrajectoryTransition.assignment_id == assignment_id)
        .order_by(TrajectoryTransition.sequence)
    )
    return [TrajectoryHistoryView.model_validate(entry) for entry in entries]


def _view(assignment: TrajectoryAssignment, history: list[TrajectoryHistoryView]) -> TrajectoryView:
    return TrajectoryView.model_validate(
        {
            "id": assignment.id,
            "plan_id": assignment.plan_id,
            "plan_item_id": assignment.plan_item_id,
            "teacher_id": assignment.teacher_id,
            "student_id": assignment.student_id,
            "kind": assignment.kind,
            "payload": assignment.payload,
            "status": assignment.status,
            "created_at": assignment.created_at,
            "history": history,
        }
    )


async def _require_included(session: AsyncSession, item: PlanItem) -> None:
    if item.kind == "facultative":
        raise ApiError(422, "curriculum_facultative_read_only", "Факультатив доступен для просмотра")
    if item.elective_group is not None and item.id not in await selected_item_ids(session, item.plan_id):
        raise ApiError(422, "curriculum_elective_not_selected", "Электив не включён в учебный план")


async def create_trajectory(
    session: AsyncSession, teacher_id: UUID, command: CreateTrajectory
) -> TrajectoryView:
    """Создать черновик назначения по элементу активного ИУП."""
    plan = await require_plan(session, command.plan_id, write=True)
    item = await require_item(session, plan.id, command.item_id)
    await _require_included(session, item)
    now = datetime.now(UTC)
    assignment = TrajectoryAssignment(
        id=uuid4(),
        plan_id=plan.id,
        plan_item_id=item.id,
        student_id=plan.student_id,
        teacher_id=teacher_id,
        kind=command.kind,
        payload=command.payload,
        status="draft",
        created_at=now,
    )
    session.add(assignment)
    await session.flush()
    initial = TrajectoryTransition(
        assignment_id=assignment.id,
        sequence=1,
        actor_id=teacher_id,
        from_status=None,
        to_status="draft",
        comment=None,
        occurred_at=now,
    )
    session.add(initial)
    await publish(
        session,
        CURRICULUM_TRAJECTORY_ASSIGNED,
        str(assignment.id),
        {
            "assignment_id": str(assignment.id),
            "plan_id": str(plan.id),
            "item_id": str(item.id),
            "status": "draft",
        },
    )
    return _view(assignment, [TrajectoryHistoryView.model_validate(initial)])


async def transition_trajectory(
    session: AsyncSession,
    assignment: TrajectoryAssignment,
    actor_id: UUID,
    target: TrajectoryStatus,
    comment: str | None = None,
) -> TrajectoryView:
    """Провести допустимый переход с историей и событием в одной транзакции."""
    await require_plan(session, assignment.plan_id, write=True)
    await session.refresh(assignment)
    if (target == "proposed" and actor_id != assignment.teacher_id) or (
        target in {"accepted", "rejected"} and actor_id != assignment.student_id
    ):
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    history = await _history(session, assignment.id)
    previous = history[-1]
    if assignment.status == target and previous.actor_id == actor_id and previous.comment == comment:
        return _view(assignment, history)
    if target not in _NEXT_STATES[assignment.status]:
        raise ApiError(422, "invalid_trajectory_transition", "Недопустимый переход состояния траектории")

    if target in {"proposed", "accepted"}:
        await _require_included(
            session, await require_item(session, assignment.plan_id, assignment.plan_item_id)
        )
    transition = TrajectoryTransition(
        assignment_id=assignment.id,
        sequence=previous.sequence + 1,
        actor_id=actor_id,
        from_status=assignment.status,
        to_status=target,
        comment=comment,
        occurred_at=datetime.now(UTC),
    )
    assignment.status = target
    session.add(transition)
    await publish(
        session,
        CURRICULUM_TRAJECTORY_TRANSITIONED,
        str(assignment.id),
        {
            "assignment_id": str(assignment.id),
            "from_status": transition.from_status,
            "status": target,
        },
    )
    return _view(assignment, [*history, TrajectoryHistoryView.model_validate(transition)])


async def trajectory_progress(
    session: AsyncSession, assignment: TrajectoryAssignment, item: PlanItem
) -> TrajectoryProgressView:
    """Получить состояние согласования и темы только выделенного элемента."""
    await require_plan(session, assignment.plan_id)
    await session.refresh(assignment)
    await session.refresh(item, attribute_names=["topics"])
    done = {
        mark.topic_id: mark.done_at
        for mark in await session.scalars(select(TopicProgress).where(TopicProgress.plan_item_id == item.id))
    }
    return TrajectoryProgressView(
        assignment=_view(assignment, await _history(session, assignment.id)),
        topics=[
            TopicProgressView(topic_id=topic_id, title=title, done_at=done.get(topic_id))
            for topic_id, title in sorted(item.topics.items())
        ],
    )
