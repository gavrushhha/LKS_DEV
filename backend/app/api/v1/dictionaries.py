"""HTTP-маршруты справочников. Получение данных и кэширование — в сервисе."""

from typing import Annotated, Any
from urllib.parse import unquote_to_bytes

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.deps import require_roles
from app.core.dictionary_deps import DictionaryServiceDep
from app.core.discipline_deps import DisciplineServiceDep
from app.core.errors import ApiError, problem_docs
from app.core.grading_scale_deps import GradingScaleServiceDep
from app.schemas.dictionaries import DictionaryItem, DictionaryResult, DictionarySearch, GradingScale

router = APIRouter(
    prefix="/dictionaries",
    tags=["Dictionaries"],
    dependencies=[Depends(require_roles("student", "teacher", "methodist", "curator", "admin"))],
)
_DICTIONARY_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Совпадения в пределах limit или пустой массив",
        "headers": {
            "X-Results-Truncated": {
                "description": "true, если совпадений больше limit. Иначе false. Для уточнения измените q.",
                "required": True,
                "schema": {"type": "boolean"},
            }
        },
        "content": {"application/json": {"schema": {"maxItems": 20}}},
    },
    **problem_docs(
        {
            400: (
                "validation_error с полем ошибки. Обязателен непустой q в кодировке UTF-8. "
                "Запрещены повторы q и limit, параметры after_id, cursor, offset и page."
            ),
            401: "Требуется аутентификация",
            403: "Недостаточно прав для чтения справочников",
            503: "Источник справочников недоступен или содержит некорректные данные",
        }
    ),
}


async def _search(request: Request, search: Annotated[DictionarySearch, Query()]) -> DictionarySearch:
    params = request.query_params
    for field in ("q", "limit", "after_id", "cursor", "offset", "page"):
        if field in params and (field not in ("q", "limit") or len(params.getlist(field)) > 1):
            raise ApiError(
                400,
                "validation_error",
                "Ошибка валидации",
                errors=[{"field": f"query.{field}", "message": "Пагинация и повторы параметров запрещены"}],
            )
    # Starlette заменяет повреждённые байты на U+FFFD. Отличить их от буквального U+FFFD
    # можно только по исходному значению параметра до декодирования.
    for param in request.scope["query_string"].split(b"&"):
        name, _, value = param.partition(b"=")
        if unquote_to_bytes(name) == b"q":
            try:
                unquote_to_bytes(value).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ApiError(
                    400,
                    "validation_error",
                    "Ошибка валидации",
                    errors=[{"field": "query.q", "message": "Ожидается строка в кодировке UTF-8"}],
                ) from exc
            break
    return search


SearchDep = Annotated[DictionarySearch, Depends(_search)]


def _results[T](response: Response, result: DictionaryResult[T]) -> list[T]:
    response.headers["X-Results-Truncated"] = "true" if result.truncated else "false"
    return result.items


@router.get(
    "/groups",
    summary="Учебные группы",
    operation_id="listGroups",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_groups(
    response: Response, search: SearchDep, service: DictionaryServiceDep
) -> list[DictionaryItem]:
    """Искать по полному или краткому названию группы, включая архивные группы. Порядок по числовому ID."""
    return _results(response, await service.list_items("groups", search))


@router.get(
    "/disciplines",
    summary="Дисциплины",
    operation_id="listDisciplines",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_disciplines(
    response: Response, search: SearchDep, service: DisciplineServiceDep
) -> list[DictionaryItem]:
    """Искать по названию или коду (непустой user_code, иначе number). Порядок по числовому ID."""
    return _results(response, await service.list_items(search))


@router.get(
    "/teachers",
    summary="Преподаватели",
    operation_id="listTeachers",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_teachers(
    response: Response, search: SearchDep, service: DictionaryServiceDep
) -> list[DictionaryItem]:
    """Искать по ФИО без пустых частей, включая выбывших преподавателей. Порядок по числовому ID."""
    return _results(response, await service.list_items("teachers", search))


@router.get(
    "/rooms",
    summary="Аудитории",
    operation_id="listRooms",
    response_model_exclude_none=True,
    responses=_DICTIONARY_RESPONSES,
)
async def list_rooms(
    response: Response, search: SearchDep, service: DictionaryServiceDep
) -> list[DictionaryItem]:
    """Искать по названию или номеру аудитории. Порядок по числовому ID."""
    return _results(response, await service.list_items("rooms", search))


@router.get(
    "/grading-scales",
    summary="Шкалы оценивания",
    operation_id="listGradingScales",
    responses=_DICTIONARY_RESPONSES,
)
async def list_grading_scales(
    response: Response, search: SearchDep, service: GradingScaleServiceDep
) -> list[GradingScale]:
    """Искать по названию неархивного шаблона шкалы. Порядок по названию, затем ID."""
    return _results(response, await service.list_scales(search))
