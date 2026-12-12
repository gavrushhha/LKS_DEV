"""Операции с локальными шаблонами шкал."""

from fastapi import APIRouter, Depends

from app.core.deps import require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.grading_scale_deps import GradingScaleServiceDep
from app.schemas.dictionaries import GradingScale, GradingScaleCreate

router = APIRouter(prefix="/grading-scales", tags=["Grading scales"])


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
