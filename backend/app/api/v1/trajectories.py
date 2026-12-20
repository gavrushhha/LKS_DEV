"""Назначение, согласование и прогресс индивидуальных траекторий."""

from uuid import UUID

from fastapi import APIRouter

from app.core.access_deps import AccessClientDep
from app.core.curriculum_access import (
    require_assignment,
    require_student_response,
    require_teacher_progress,
    require_teacher_write,
)
from app.core.deps import CurrentUser
from app.core.errors import ApiError, problem_docs
from app.core.lks_db import LksSessionDep
from app.repositories.gradebook_repository import GradebookRepository
from app.schemas.curriculum import CreateTrajectory, RespondTrajectory, TrajectoryProgressView, TrajectoryView
from app.services.gradebook import GradebookService
from app.services.trajectories import create_trajectory, trajectory_progress, transition_trajectory

router = APIRouter(
    prefix="/trajectories",
    tags=["trajectories"],
    responses=problem_docs(
        {
            400: "Некорректные данные",
            401: "Требуется аутентификация",
            403: "Недостаточно прав",
            404: "Активный план или элемент не найдены",
            503: "Обязательная зависимость недоступна",
        }
    ),
)

_TRANSITION_PROBLEM = problem_docs({422: "Недопустимый переход или элемент не включён в ИУП"})


@router.post(
    "/assignments",
    status_code=201,
    summary="Создать черновик назначения",
    responses=problem_docs({422: "Элемент не включён в ИУП"}),
)
async def create_assignment(
    session: LksSessionDep, access: AccessClientDep, user: CurrentUser, command: CreateTrajectory
) -> TrajectoryView:
    """Создать назначение преподавателя в его учебной области."""
    async with session.begin():
        teacher_id = await require_teacher_write(session, access, user, command.plan_id, command.item_id)
        return await create_trajectory(session, teacher_id, command)


@router.post(
    "/assignments/{assignment_id}/propose",
    summary="Предложить траекторию студенту",
    responses=_TRANSITION_PROBLEM,
)
async def propose_assignment(
    session: LksSessionDep, access: AccessClientDep, user: CurrentUser, assignment_id: UUID
) -> TrajectoryView:
    """Отправить собственный черновик траектории студенту на согласование."""
    async with session.begin():
        assignment, _ = await require_assignment(session, user, assignment_id, role="teacher")
        teacher_id = await require_teacher_write(
            session, access, user, assignment.plan_id, assignment.plan_item_id
        )
        return await transition_trajectory(session, assignment, teacher_id, "proposed")


@router.post(
    "/assignments/{assignment_id}/accept", summary="Принять предложение", responses=_TRANSITION_PROBLEM
)
async def accept_assignment(
    session: LksSessionDep,
    access: AccessClientDep,
    user: CurrentUser,
    assignment_id: UUID,
    decision: RespondTrajectory | None = None,
) -> TrajectoryView:
    """Принять адресованное студенту предложение."""
    async with session.begin():
        assignment = await require_student_response(session, access, user, assignment_id)
        return await transition_trajectory(
            session, assignment, assignment.student_id, "accepted", decision.comment if decision else None
        )


@router.post(
    "/assignments/{assignment_id}/reject", summary="Отклонить предложение", responses=_TRANSITION_PROBLEM
)
async def reject_assignment(
    session: LksSessionDep,
    access: AccessClientDep,
    user: CurrentUser,
    assignment_id: UUID,
    decision: RespondTrajectory | None = None,
) -> TrajectoryView:
    """Отклонить адресованное студенту предложение."""
    async with session.begin():
        assignment = await require_student_response(session, access, user, assignment_id)
        return await transition_trajectory(
            session, assignment, assignment.student_id, "rejected", decision.comment if decision else None
        )


@router.get("/assignments/{assignment_id}/progress", summary="Получить прогресс назначения")
async def read_progress(
    session: LksSessionDep,
    access: AccessClientDep,
    user: CurrentUser,
    assignment_id: UUID,
) -> TrajectoryProgressView:
    """Получить прогресс в области назначения и отдельно разрешённой области зачётки."""
    assignment, item = await require_teacher_progress(session, access, user, assignment_id)
    progress = await trajectory_progress(session, assignment, item)
    if item.offering_id is not None:
        gradebook = GradebookService(GradebookRepository(session), access)
        try:
            progress.gradebook = await gradebook.offering_progress(
                user, assignment.student_id, item.offering_id
            )
        except ApiError as exc:
            if exc.status_code not in {403, 404, 503}:
                raise
    return progress
