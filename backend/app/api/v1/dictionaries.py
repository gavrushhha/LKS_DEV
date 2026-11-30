"""HTTP-маршруты справочников. Получение данных и кэширование — в сервисе."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response

from app.core.deps import require_roles
from app.core.dictionary_deps import DictionaryServiceDep
from app.core.discipline_deps import DisciplineServiceDep
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.grading_scale_deps import GradingScaleServiceDep
from app.schemas.dictionaries import DictionaryItem, GradingScale

router = APIRouter(
    prefix="/dictionaries",
    tags=["Dictionaries"],
    dependencies=[Depends(require_roles("student", "teacher", "methodist", "curator", "admin"))],
)
_DICTIONARY_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {
        "description": "Требуется аутентификация",
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    },
    503: {
        "description": "Источник справочников недоступен или содержит некорректные данные",
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    },
    403: {
        "description": "Недостаточно прав для чтения справочников",
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    },
}
_DISCIPLINE_BAD_REQUEST: dict[int | str, dict[str, Any]] = {
    400: {
        "description": "Некорректные параметры запроса",
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    },
}


@router.get(
    "/groups",
    summary="Учебные группы",
    operation_id="listGroups",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_groups(service: DictionaryServiceDep) -> list[DictionaryItem]:
    """Получить группы из кэша или локальной копии Т2."""
    return await service.list_items("groups")


@router.get(
    "/disciplines",
    summary="Дисциплины",
    operation_id="listDisciplines",
    response_model_exclude_none=True,
    responses={
        **_DICTIONARY_RESPONSES,
        **_DISCIPLINE_BAD_REQUEST,
        200: {
            "headers": {
                "X-Next-Cursor": {
                    "description": "ID для after_id следующей страницы; отсутствует на последней странице",
                    "schema": {"type": "string"},
                }
            }
        },
    },
)
async def list_disciplines(
    response: Response,
    service: DisciplineServiceDep,
    q: Annotated[
        str | None,
        Query(max_length=200, description="Подстрока кода или названия; нулевой символ недопустим"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    after_id: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{0,18}$", max_length=19)] = None,
) -> list[DictionaryItem]:
    """Получить страницу дисциплин с поиском по коду и названию в БД Т2."""
    result = await service.list_items(q, limit=limit, after_id=after_id)
    if result.next_cursor is not None:
        response.headers["X-Next-Cursor"] = result.next_cursor
    return result.items


@router.get(
    "/teachers",
    summary="Преподаватели",
    operation_id="listTeachers",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_teachers(service: DictionaryServiceDep) -> list[DictionaryItem]:
    """Получить преподавателей из кэша или локальной копии Т2."""
    return await service.list_items("teachers")


@router.get(
    "/rooms",
    summary="Аудитории",
    operation_id="listRooms",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_rooms(service: DictionaryServiceDep) -> list[DictionaryItem]:
    """Получить аудитории из кэша или локальной копии Т2."""
    return await service.list_items("rooms")


@router.get(
    "/grading-scales",
    summary="Шкалы оценивания",
    operation_id="listGradingScales",
    responses=_DICTIONARY_RESPONSES,
)
async def list_grading_scales(service: GradingScaleServiceDep) -> list[GradingScale]:
    """Получить шкалы с явным null для незаполненных необязательных полей."""
    return await service.list_scales()
