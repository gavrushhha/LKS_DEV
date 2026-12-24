"""Ресурсные проверки для ИУП и назначений по матрице прав."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.models.courses import DisciplineOffering
from app.models.curriculum import IndividualPlan, PlanItem, TrajectoryAssignment
from app.models.journal import JournalStudent, Offering
from app.models.schedule_dictionary import ScheduleDiscipline
from app.repositories.curriculum import offering_matches_discipline, offering_registry_id
from app.repositories.dictionary_read import dictionary_model


def _denied() -> ApiError:
    return ApiError(403, "insufficient_scope", "Недостаточно прав")


async def _require_grant(
    access: AccessClient, user: User, resource: str, resource_id: UUID, action: str
) -> None:
    if not await access.has_access(user.id, resource, str(resource_id), action):
        raise _denied()


def curriculum_actor(user: User, role: str) -> UUID:
    """Проверить предусмотренную операцией роль и получить серверный UUID."""
    if role not in user.roles:
        raise _denied()
    return grade_actor_id(user)


async def require_student_plan(
    session: AsyncSession, access: AccessClient, user: User, plan_id: UUID, action: str
) -> None:
    """Проверить владельца активного ИУП и разрешение на операцию."""
    student_id = curriculum_actor(user, "student")
    owned = await session.scalar(
        select(IndividualPlan.id).where(
            IndividualPlan.id == plan_id,
            IndividualPlan.student_id == student_id,
            IndividualPlan.retired_at.is_(None),
        )
    )
    if owned is None:
        raise _denied()
    await _require_grant(access, user, "curriculum_plan", plan_id, action)


async def _require_teaching_scope(
    session: AsyncSession,
    access: AccessClient,
    user: User,
    teacher_id: UUID,
    student_id: UUID,
    offering_id: UUID | None,
    discipline_id: str | None,
) -> None:
    if offering_id is None:
        await _require_grant(access, user, "student", student_id, "trajectory_teach")
        return
    if discipline_id is None:
        raise _denied()
    discipline = dictionary_model(ScheduleDiscipline, settings.dictionary_db_schema)
    scope = (
        await session.execute(
            select(offering_registry_id(), discipline.source_guid)
            .select_from(Offering)
            .join(JournalStudent, JournalStudent.group_id == Offering.group_id)
            .join(discipline, discipline.source_id == discipline_id)
            .where(
                Offering.id == offering_id,
                Offering.teacher_id == teacher_id,
                JournalStudent.id == student_id,
            )
            .with_for_update(read=True, of=(Offering, JournalStudent, discipline))
        )
    ).one_or_none()
    if scope is None or not offering_matches_discipline(scope.source_guid, scope.curriculum_unit_id):
        raise _denied()
    # Импорт блокирует строку Offering перед снятием назначения. После получения
    # блокировки читаем актуальную привязку, сохраняя старые строки без проекции.
    active = await session.scalar(
        select(DisciplineOffering.active).where(DisciplineOffering.offering_id == offering_id)
    )
    if active is False:
        raise _denied()


async def require_teacher_write(
    session: AsyncSession, access: AccessClient, user: User, plan_id: UUID, item_id: UUID
) -> UUID:
    """Проверить право преподавателя назначать траекторию указанному студенту."""
    teacher_id = curriculum_actor(user, "teacher")
    # Область назначения читается после блокировки, общей с обновлением снимка.
    student_id = await session.scalar(
        select(IndividualPlan.student_id)
        .where(IndividualPlan.id == plan_id, IndividualPlan.retired_at.is_(None))
        .with_for_update()
    )
    if student_id is None:
        raise _denied()
    scope = (
        await session.execute(
            select(PlanItem.offering_id, PlanItem.discipline_id).where(
                PlanItem.plan_id == plan_id, PlanItem.id == item_id
            )
        )
    ).one_or_none()
    if scope is None:
        raise _denied()
    offering_id, discipline_id = scope
    await _require_grant(access, user, "student", student_id, "trajectory_write")
    await _require_teaching_scope(session, access, user, teacher_id, student_id, offering_id, discipline_id)
    return teacher_id


async def require_assignment(
    session: AsyncSession, user: User, assignment_id: UUID, *, role: str
) -> tuple[TrajectoryAssignment, PlanItem]:
    """Проверить участие пользователя в активном назначении и его связь с ИУП."""
    actor = curriculum_actor(user, role)
    actor_column = TrajectoryAssignment.teacher_id if role == "teacher" else TrajectoryAssignment.student_id
    row = (
        await session.execute(
            select(TrajectoryAssignment, PlanItem)
            .join(
                PlanItem,
                (PlanItem.id == TrajectoryAssignment.plan_item_id)
                & (PlanItem.plan_id == TrajectoryAssignment.plan_id),
            )
            .join(IndividualPlan, IndividualPlan.id == TrajectoryAssignment.plan_id)
            .where(
                TrajectoryAssignment.id == assignment_id,
                actor_column == actor,
                IndividualPlan.retired_at.is_(None),
                IndividualPlan.student_id == TrajectoryAssignment.student_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise _denied()
    assignment, item = row
    return assignment, item


async def require_student_response(
    session: AsyncSession, access: AccessClient, user: User, assignment_id: UUID
) -> TrajectoryAssignment:
    """Проверить право получателя ответить на предложение."""
    assignment, _ = await require_assignment(session, user, assignment_id, role="student")
    await _require_grant(access, user, "trajectory_assignment", assignment.id, "respond")
    return assignment


async def require_teacher_progress(
    session: AsyncSession, access: AccessClient, user: User, assignment_id: UUID
) -> tuple[TrajectoryAssignment, PlanItem]:
    """Проверить право преподавателя читать прогресс своего назначения."""
    assignment, item = await require_assignment(session, user, assignment_id, role="teacher")
    await _require_grant(access, user, "trajectory_assignment", assignment.id, "read")
    await _require_teaching_scope(
        session,
        access,
        user,
        assignment.teacher_id,
        assignment.student_id,
        item.offering_id,
        item.discipline_id,
    )
    return assignment, item
