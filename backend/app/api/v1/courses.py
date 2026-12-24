"""HTTP-интерфейс закреплённых дисциплин и редакций РПД и ФОС."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response

from app.core.course_deps import CourseServiceDep
from app.core.errors import problem_docs
from app.schemas.courses import Course, DocumentKind, VersionInfo

router = APIRouter(
    prefix="/courses",
    tags=["Courses"],
    responses=problem_docs(
        {
            400: "Некорректные параметры",
            401: "Требуется аутентификация",
            403: "Недостаточно прав",
            503: "Политика доступа, база или хранилище недоступны",
        }
    ),
)

_LIMIT = Annotated[int, Query(ge=1, le=200)]
_OFFSET = Annotated[int, Query(ge=0, le=2**63 - 1)]
_PDF = {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}


@router.get(
    "",
    operation_id="listCourses",
    summary="Получить свои закреплённые дисциплины",
    description=(
        "Только активные назначения с course_list на offering и группу до пагинации.\n\n"
        "Преподаватель видит свои дисциплины, методист и администратор — свою зону.\n"
        "Студенту доступны только метаданные своих дисциплин в текущей группе."
    ),
)
async def list_courses(
    service: CourseServiceDep,
    teacher_id: UUID | None = None,
    period_id: UUID | None = None,
    group_id: Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"^[^\x00]+$")] = None,
    limit: _LIMIT = 50,
    offset: _OFFSET = 0,
) -> list[Course]:
    """Получить страницу доступных пользователю дисциплин."""
    return await service.courses(period_id, group_id, teacher_id, limit, offset)


def _document_routes(kind: DocumentKind, label: str) -> None:
    path = "/{offering_id}/" + kind

    @router.get(
        path,
        operation_id="download" + kind.upper(),
        summary=f"Скачать {label}",
        description=(
            f"Для своих назначений преподавателя или зоны методиста и администратора. "
            f"Нужно {kind}_download на offering и группу. Права проверяются до и после чтения PDF. "
            "Без номера версии выдаётся последняя успешно опубликованная редакция."
        ),
        response_class=Response,
        responses={
            200: {
                "description": "Файл документа",
                "content": _PDF,
                "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
            },
            **problem_docs({404: "Версия не найдена"}),
        },
    )
    async def download(
        offering_id: UUID,
        service: CourseServiceDep,
        version: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
    ) -> Response:
        """Скачать действующую или выбранную редакцию."""
        info, content = await service.download(kind, offering_id, version)
        return Response(
            content,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{kind}-{info.version}.pdf"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post(
        path,
        operation_id="upload" + kind.upper(),
        status_code=201,
        summary=f"Загрузить редакцию {label}",
        description=(
            f"Преподаватель своего активного назначения или методист своей зоны. "
            f"Нужно {kind}_upload на offering и группу. При публикации права и состояние проверяются заново."
        ),
        openapi_extra={"requestBody": {"required": True, "content": _PDF}},
        responses=problem_docs(
            {
                409: "Ведомость зафиксирована, подписана или закрыта",
                413: "Превышен размер файла",
                415: "Ожидается application/pdf",
                422: "Некорректный файл PDF",
            }
        ),
    )
    async def upload(offering_id: UUID, service: CourseServiceDep, request: Request) -> VersionInfo:
        """Добавить редакцию без изменения старых файлов."""
        return await service.upload(
            kind, offering_id, request.headers.get("content-type", ""), request.stream()
        )

    @router.get(
        path + "/versions",
        operation_id="list" + kind.upper() + "Versions",
        summary=f"Получить историю {label}",
        description=(
            f"Метаданные редакций для преподавателя своего активного назначения или зоны методиста "
            f"и администратора. Нужно {kind}_history на offering и группу."
        ),
    )
    async def history(
        offering_id: UUID,
        service: CourseServiceDep,
        limit: _LIMIT = 50,
        offset: _OFFSET = 0,
    ) -> list[VersionInfo]:
        """Прочитать список редакций от последней к первой."""
        return await service.history(kind, offering_id, limit, offset)


_document_routes("rpd", "РПД")
_document_routes("fos", "ФОС")
