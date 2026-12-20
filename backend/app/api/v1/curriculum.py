"""Чтение ИУП, выбор элективов и завершение тем."""

from uuid import UUID

from fastapi import APIRouter

from app.core.access_deps import AccessClientDep
from app.core.curriculum_access import curriculum_actor, require_student_plan
from app.core.deps import CurrentUser
from app.core.errors import ApiError, problem_docs
from app.core.lks_db import LksSessionDep
from app.repositories.curriculum import find_plan_id
from app.schemas.curriculum import (
    ElectiveChoiceView,
    IndividualPlanView,
    PlanWorkload,
    SourceKey,
    TopicProgressView,
    Year,
)
from app.services.curriculum import calculate_plan_workload, change_elective, complete_topic, get_plan

router = APIRouter(
    prefix="/curriculum/me",
    tags=["curriculum"],
    responses=problem_docs(
        {
            400: "Некорректный запрос или превышение лимита",
            401: "Требуется аутентификация",
            403: "Недостаточно прав",
            404: "План, элемент или тема не найдены",
            503: "Обязательная зависимость недоступна",
        }
    ),
)


@router.get("", summary="Получить свой индивидуальный учебный план")
async def read_plan(
    session: LksSessionDep, access: AccessClientDep, user: CurrentUser, year: Year
) -> IndividualPlanView:
    """Получить активный ИУП текущего студента за учебный год."""
    student_id = curriculum_actor(user, "student")
    plan_id = await find_plan_id(session, student_id, year)
    if plan_id is None:
        raise ApiError(404, "curriculum_plan_not_found", "Подтверждённый индивидуальный план не найден")
    await require_student_plan(session, access, user, plan_id, "read")
    return await get_plan(session, plan_id)


@router.get("/{plan_id}/summary", summary="Получить сводку нагрузки своего плана")
async def read_plan_summary(
    session: LksSessionDep, access: AccessClientDep, user: CurrentUser, plan_id: UUID
) -> PlanWorkload:
    """Рассчитать сводку часов и зачётных единиц собственного плана."""
    await require_student_plan(session, access, user, plan_id, "read")
    return await calculate_plan_workload(session, plan_id)


@router.post(
    "/{plan_id}/electives/{item_id}/choose",
    summary="Выбрать электив",
    responses=problem_docs({409: "Окно записи на элективы закрыто"}),
)
async def choose_elective(
    session: LksSessionDep, access: AccessClientDep, user: CurrentUser, plan_id: UUID, item_id: UUID
) -> ElectiveChoiceView:
    """Записать студента на электив своего плана."""
    async with session.begin():
        await require_student_plan(session, access, user, plan_id, "elective_write")
        return await change_elective(session, plan_id, item_id, choose=True)


@router.post(
    "/{plan_id}/electives/{item_id}/cancel",
    summary="Отменить выбор электива",
    responses=problem_docs({409: "Окно записи на элективы закрыто"}),
)
async def cancel_elective(
    session: LksSessionDep, access: AccessClientDep, user: CurrentUser, plan_id: UUID, item_id: UUID
) -> ElectiveChoiceView:
    """Отменить запись студента на электив своего плана."""
    async with session.begin():
        await require_student_plan(session, access, user, plan_id, "elective_write")
        return await change_elective(session, plan_id, item_id, choose=False)


@router.post(
    "/{plan_id}/items/{item_id}/topics/complete",
    summary="Отметить выполнение темы",
    responses=problem_docs({409: "Элемент плана недоступен для отметки темы"}),
)
async def mark_topic_complete(
    session: LksSessionDep,
    access: AccessClientDep,
    user: CurrentUser,
    plan_id: UUID,
    item_id: UUID,
    topic_id: SourceKey,
) -> TopicProgressView:
    """Сохранить отметку о выполнении темы в своём плане."""
    async with session.begin():
        await require_student_plan(session, access, user, plan_id, "topic_complete")
        return await complete_topic(session, plan_id, item_id, topic_id)
