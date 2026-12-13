"""Операции с локальными шаблонами шкал."""

from uuid import UUID

from fastapi import APIRouter, Depends

from app.core.deps import CurrentUser, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.grading_scale_deps import GradingScaleServiceDep, ResourceGradingScaleServiceDep
from app.schemas.dictionaries import GradingScale, GradingScaleCreate

router = APIRouter(prefix="/grading-scales", tags=["Grading scales"])


@router.get(
    "",
    operation_id="listResourceGradingScales",
    summary="Связанные локальные шаблоны шкал",
    description=(
        "Student/parent/teacher/curator читают только связанные шкалы; parent через ребёнка, "
        "curator через свои группы. Methodist/admin читают все локальные шаблоны. "
        "Учебная связь и ресурсные права проверяются сервером; фильтры только сужают область."
    ),
    responses={
        code: {
            "description": title,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, title in (
            (400, "Некорректные фильтры"),
            (401, "Требуется аутентификация"),
            (403, "Недостаточно прав"),
            (503, "Проверка прав или БД недоступна"),
        )
    },
)
async def list_resource_grading_scales(
    user: CurrentUser,
    service: ResourceGradingScaleServiceDep,
    offering_id: UUID | None = None,
    scale_id: UUID | None = None,
) -> list[GradingScale]:
    """Получить только шаблоны, доступные в подтверждённой области."""
    return await service.read(user, offering_id=offering_id, scale_id=scale_id)


@router.post(
    "",
    status_code=201,
    operation_id="createGradingScale",
    summary="Создать локальный шаблон шкалы",
    description="Доступно methodist и admin. Шаблон не отправляется в Тандем.",
    dependencies=[Depends(require_roles("methodist", "admin"))],
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректный запрос"),
            (401, "Требуется аутентификация"),
            (403, "Недостаточно прав"),
            (503, "Источник данных недоступен"),
        )
    },
)
async def create_grading_scale(data: GradingScaleCreate, service: GradingScaleServiceDep) -> GradingScale:
    """Создать локальный шаблон шкалы оценивания."""
    return await service.create_local_scale(data)
