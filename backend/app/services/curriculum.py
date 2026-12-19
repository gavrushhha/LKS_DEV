"""Выбор элективов, расчёт нагрузки и отметка тем ИУП."""

from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import CURRICULUM_ELECTIVES_CHANGED, CURRICULUM_TOPIC_PROGRESS_CHANGED
from app.models.curriculum import (
    ElectiveChoice,
    IndividualPlan,
    PlanItem,
    TopicProgress,
    TrajectoryAssignment,
)
from app.repositories.curriculum import plan_items, require_item, require_plan, selected_item_ids
from app.schemas.curriculum import (
    ElectiveChoiceView,
    IndividualPlanView,
    PlanItemView,
    PlanWorkload,
    TopicProgressView,
    TrajectoryProposalView,
)

REFLECTED_TRAJECTORY_STATES = ("accepted", "active", "closed")


def is_included(item: PlanItem, selected: set[UUID]) -> bool:
    """Проверить, учитывается ли элемент в текущем плане студента."""
    return item.kind != "facultative" and (item.elective_group is None or item.id in selected)


def plan_workload(items: list[PlanItem], selected: set[UUID]) -> PlanWorkload:
    """Сложить нагрузку включённых и независимо подтверждённых завершённых элементов."""
    included = [item for item in items if is_included(item, selected)]
    earned = [item for item in included if item.earned is True]
    return PlanWorkload(
        planned_hours=sum(item.hours for item in included),
        planned_credits=sum((item.credits for item in included), Decimal(0)),
        earned_hours=sum(item.hours for item in earned),
        earned_credits=sum((item.credits for item in earned), Decimal(0)),
        earned_complete=all(item.earned is not None for item in included),
    )


async def _view(
    session: AsyncSession, plan: IndividualPlan, items: list[PlanItem], selected: set[UUID]
) -> IndividualPlanView:
    progress: dict[UUID, dict[str, datetime]] = defaultdict(dict)
    for mark in await session.scalars(
        select(TopicProgress).where(TopicProgress.plan_item_id.in_([item.id for item in items]))
    ):
        progress[mark.plan_item_id][mark.topic_id] = mark.done_at
    trajectories: dict[UUID, list[UUID]] = defaultdict(list)
    proposals: dict[UUID, list[TrajectoryProposalView]] = defaultdict(list)
    for trajectory in await session.scalars(
        select(TrajectoryAssignment)
        .where(
            TrajectoryAssignment.plan_id == plan.id,
            TrajectoryAssignment.status.in_((*REFLECTED_TRAJECTORY_STATES, "proposed")),
        )
        .order_by(TrajectoryAssignment.created_at, TrajectoryAssignment.id)
    ):
        if trajectory.status == "proposed":
            proposals[trajectory.plan_item_id].append(TrajectoryProposalView.model_validate(trajectory))
        else:
            trajectories[trajectory.plan_item_id].append(trajectory.id)

    return IndividualPlanView.model_validate(
        {
            "id": plan.id,
            "student_id": plan.student_id,
            "program_id": plan.program_id,
            "year": plan.year,
            "max_hours": plan.max_hours,
            "max_credits": plan.max_credits,
            "electives_open_at": plan.electives_open_at,
            "electives_close_at": plan.electives_close_at,
            "workload": plan_workload(items, selected),
            "elective_rules": plan.elective_rules,
            "items": [
                PlanItemView(
                    id=item.id,
                    discipline_id=item.discipline_id,
                    kind=item.kind,
                    source_registry_id=item.source_registry_id,
                    title=item.title,
                    hours=item.hours,
                    credits=item.credits,
                    elective_group=item.elective_group,
                    elective_option=item.elective_option,
                    offering_id=item.offering_id,
                    included=is_included(item, selected),
                    earned=item.earned,
                    trajectory_ids=trajectories[item.id],
                    trajectory_proposals=proposals[item.id],
                    topics=[
                        TopicProgressView(
                            topic_id=topic_id, title=title, done_at=progress[item.id].get(topic_id)
                        )
                        for topic_id, title in sorted(item.topics.items())
                    ],
                )
                for item in items
            ],
        }
    )


async def get_plan(session: AsyncSession, plan_id: UUID) -> IndividualPlanView:
    """Получить согласованное представление ИУП."""
    plan = await require_plan(session, plan_id)
    return await _view(
        session, plan, await plan_items(session, plan.id), await selected_item_ids(session, plan.id)
    )


async def calculate_plan_workload(session: AsyncSession, plan_id: UUID) -> PlanWorkload:
    """Получить плановые и заработанные часы и зачётные единицы ИУП."""
    plan = await require_plan(session, plan_id)
    return plan_workload(await plan_items(session, plan.id), await selected_item_ids(session, plan.id))


async def change_elective(
    session: AsyncSession, plan_id: UUID, item_id: UUID, *, choose: bool
) -> ElectiveChoiceView:
    """Выбрать или отменить вариант в действующем окне записи."""
    plan = await require_plan(session, plan_id, write=True)
    now = datetime.now(UTC)
    if (
        plan.electives_open_at is None
        or plan.electives_close_at is None
        or not (plan.electives_open_at <= now < plan.electives_close_at)
    ):
        raise ApiError(409, "elective_window_closed", "Окно записи на элективы закрыто")
    item = await require_item(session, plan.id, item_id)
    if item.elective_group is None:
        raise ApiError(400, "invalid_elective_choice", "Элемент плана не является элективом")

    items = await plan_items(session, plan.id)
    option = {item.id}
    if item.elective_option is not None:
        option = {
            part.id
            for part in items
            if (part.elective_group, part.elective_option) == (item.elective_group, item.elective_option)
        }
    selected = await selected_item_ids(session, plan.id)
    proposed = selected | option if choose else selected - option
    result = ElectiveChoiceView(plan_id=plan.id, item_id=item.id, selected=choose)
    if proposed == selected:
        return result
    if choose:
        options = {
            (part.elective_option is not None, part.elective_option or str(part.id))
            for part in items
            if part.id in proposed and part.elective_group == item.elective_group
        }
        count = len(options)
        if count > plan.elective_rules[item.elective_group]["maximum"]:
            raise ApiError(400, "elective_count_out_of_range", "Превышено количество элективов в группе")
        workload = plan_workload(items, proposed)
        if workload.planned_hours > plan.max_hours:
            raise ApiError(400, "curriculum_hours_exceeded", "Превышен лимит учебных часов")
        if workload.planned_credits > plan.max_credits:
            raise ApiError(400, "curriculum_credits_exceeded", "Превышен лимит зачётных единиц")
        session.add_all(
            ElectiveChoice(plan_id=plan.id, plan_item_id=part_id) for part_id in proposed - selected
        )
    else:
        await session.execute(
            delete(ElectiveChoice).where(
                ElectiveChoice.plan_id == plan.id, ElectiveChoice.plan_item_id.in_(selected - proposed)
            )
        )

    plan.updated_at = now
    await publish(
        session,
        CURRICULUM_ELECTIVES_CHANGED,
        str(plan.id),
        result.model_dump(mode="json"),
    )
    return result


async def complete_topic(
    session: AsyncSession, plan_id: UUID, item_id: UUID, topic_id: str
) -> TopicProgressView:
    """Зафиксировать первое время выполнения темы включённого элемента."""
    plan = await require_plan(session, plan_id, write=True)
    item = await require_item(session, plan.id, item_id)
    if item.kind == "facultative":
        raise ApiError(409, "curriculum_facultative_read_only", "Факультатив доступен для просмотра")
    if item.elective_group is not None and item.id not in await selected_item_ids(session, plan.id):
        raise ApiError(409, "curriculum_elective_not_selected", "Электив не включён в учебный план")
    title = item.topics.get(topic_id)
    if title is None:
        raise ApiError(404, "curriculum_topic_not_found", "Тема не найдена в данном элементе плана")
    progress = await session.get(TopicProgress, (item.id, topic_id))
    if progress is None:
        progress = TopicProgress(plan_item_id=item.id, topic_id=topic_id, done_at=datetime.now(UTC))
        session.add(progress)
        plan.updated_at = progress.done_at
        await publish(
            session,
            CURRICULUM_TOPIC_PROGRESS_CHANGED,
            str(plan.id),
            {
                "plan_id": str(plan.id),
                "item_id": str(item.id),
                "topic_id": topic_id,
            },
        )
    return TopicProgressView(topic_id=topic_id, title=title, done_at=progress.done_at)
