"""Чтение зачётной книжки, семестра и дисциплины."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Request, Response
from pydantic import BaseModel

from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.gradebook_deps import GradebookServiceDep, RetakeServiceDep
from app.core.http_cache import etag_matches, weak_etag
from app.schemas.gradebook import (
    GradebookDisciplineDetail,
    GradebookOfferingProgress,
    GradebookProgramProgress,
    GradebookSemesterDetail,
    GradebookSemesterList,
)
from app.schemas.retakes import RetakeList, RetakeResponse, RetakeTransition

_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, description in (
        (400, "Некорректный запрос"),
        (401, "Требуется аутентификация"),
        (403, "Недостаточно прав"),
        (404, "Данные зачётки не найдены"),
        (503, "Зависимость недоступна"),
    )
}
_HEADERS = {name: {"schema": {"type": "string"}} for name in ("ETag", "Cache-Control", "Vary")}
_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"headers": _HEADERS},
    304: {"description": "Данные зачётки не изменились", "headers": _HEADERS},
}
router = APIRouter(prefix="/gradebook", tags=["Gradebook"], responses=_ERRORS)
SemesterNumber = Annotated[int, Path(ge=1, le=2_147_483_647)]
DisciplineId = Annotated[str, Path(min_length=1, max_length=64)]


async def _if_none_match(
    request: Request, if_none_match: Annotated[str | None, Header()] = None
) -> str | None:
    return ",".join(request.headers.getlist("if-none-match")) if if_none_match is not None else None


Validator = Annotated[str | None, Depends(_if_none_match)]


def _conditional[T: BaseModel](payload: T, response: Response, validator: str | None) -> T | Response:
    etag = weak_etag(payload.model_dump_json())
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Authorization"}
    if etag_matches(validator, etag):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return payload


@router.get(
    "/{student_id}/semesters",
    response_model=GradebookSemesterList,
    operation_id="listGradebookSemesters",
    summary="Семестры зачётки студента",
    responses=_RESPONSES,
)
async def list_semesters(
    student_id: UUID,
    user: CurrentUser,
    service: GradebookServiceDep,
    response: Response,
    validator: Validator,
) -> GradebookSemesterList | Response:
    """Получить список доступных семестров зачётки."""
    return _conditional(await service.list_semesters(user, student_id), response, validator)


@router.get(
    "/{student_id}/semesters/{semester}",
    response_model=GradebookSemesterDetail,
    operation_id="getGradebookSemester",
    summary="Аттестации за семестр",
    responses=_RESPONSES,
)
async def get_semester(
    student_id: UUID,
    semester: SemesterNumber,
    user: CurrentUser,
    service: GradebookServiceDep,
    response: Response,
    validator: Validator,
) -> GradebookSemesterDetail | Response:
    """Получить доступные аттестации учебного семестра."""
    return _conditional(await service.semester(user, student_id, semester), response, validator)


@router.get(
    "/{student_id}/semesters/{semester}/disciplines/{discipline_id}",
    response_model=GradebookDisciplineDetail,
    operation_id="getGradebookDiscipline",
    summary="Аттестации по дисциплине за семестр",
    responses=_RESPONSES,
)
async def get_discipline(
    student_id: UUID,
    semester: SemesterNumber,
    discipline_id: DisciplineId,
    user: CurrentUser,
    service: GradebookServiceDep,
    response: Response,
    validator: Validator,
) -> GradebookDisciplineDetail | Response:
    """Получить доступные аттестации одной дисциплины."""
    return _conditional(
        await service.discipline(user, student_id, semester, discipline_id), response, validator
    )


@router.get(
    "/{student_id}/progress",
    response_model=GradebookProgramProgress,
    operation_id="getGradebookProgramProgress",
    summary="Прогресс по назначенной образовательной программе",
    responses=_RESPONSES,
)
async def get_program_progress(
    student_id: UUID,
    user: CurrentUser,
    service: GradebookServiceDep,
    response: Response,
    validator: Validator,
) -> GradebookProgramProgress | Response:
    """Получить процент завершённых дисциплин полного плана."""
    return _conditional(await service.program_progress(user, student_id), response, validator)


@router.get(
    "/{student_id}/progress/offerings/{offering_id}",
    response_model=GradebookOfferingProgress,
    operation_id="getGradebookOfferingProgress",
    summary="Состояния аттестаций одной реализации",
    responses=_RESPONSES,
)
async def get_offering_progress(
    student_id: UUID,
    offering_id: UUID,
    user: CurrentUser,
    service: GradebookServiceDep,
    response: Response,
    validator: Validator,
) -> GradebookOfferingProgress | Response:
    """Получить состояния аттестаций в пределах выбранного offering."""
    return _conditional(await service.offering_progress(user, student_id, offering_id), response, validator)


@router.get(
    "/{student_id}/assessments/{assessment_id}/retakes",
    response_model=RetakeList,
    operation_id="listGradebookRetakes",
    summary="История пересдач аттестации",
    responses=_RESPONSES,
)
async def list_retakes(
    student_id: UUID,
    assessment_id: UUID,
    user: CurrentUser,
    service: RetakeServiceDep,
    response: Response,
    validator: Validator,
) -> RetakeList | Response:
    """Получить попытки пересдач доступной аттестации."""
    return _conditional(await service.history(user, student_id, assessment_id), response, validator)


@router.post(
    "/{student_id}/retakes/{attempt_id}/transitions",
    response_model=RetakeResponse,
    operation_id="transitionGradebookRetake",
    summary="Переход состояния пересдачи по полномочию УО",
    responses={
        status: {
            "description": text,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for status, text in ((409, "Попытка или ведомость изменились"), (422, "Недопустимый переход"))
    },
)
async def transition_retake(
    student_id: UUID,
    attempt_id: UUID,
    change: RetakeTransition,
    user: CurrentUser,
    service: RetakeServiceDep,
) -> RetakeResponse:
    """Выполнить допустимый переход с причиной и аудитом."""
    return await service.transition(user, student_id, attempt_id, change)
