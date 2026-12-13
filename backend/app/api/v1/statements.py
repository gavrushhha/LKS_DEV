"""API электронных ведомостей и выгрузок сохранённых данных."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Security
from fastapi.security import APIKeyQuery
from starlette.responses import Response

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.statement_deps import StatementServiceDep
from app.schemas.statements import (
    StatementExportRequest,
    StatementFileResponse,
    StatementImport,
    StatementMutation,
    StatementPage,
    StatementResponse,
    StatementRevisionRequest,
    StatementVersionInfo,
)
from app.services.statement_export import PDF_MEDIA, XLSX_MEDIA

_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {
        "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}},
        "description": description,
    }
    for status, description in {
        400: "Некорректные параметры",
        401: "Требуется аутентификация",
        403: "Нет доступа",
        404: "Ведомость не найдена",
        409: "Конфликт состояния или версии",
        503: "Не настроена обязательная зависимость или политика",
    }.items()
}
router = APIRouter(prefix="/statements", tags=["Statements"], responses=_ERRORS)


@router.get("", response_model=StatementPage, summary="Получить доступные ведомости")
async def list_statements(
    user: CurrentUser,
    service: StatementServiceDep,
    source_status: Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"^[^\u0000]*$")] = None,
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> StatementPage:
    """Получить страницу только после проверки области каждой ведомости."""
    return await service.page(user, source_status, cursor, limit)


@router.post(
    "",
    status_code=201,
    response_model=StatementResponse,
    summary="Подготовить представление ведомости источника",
)
async def create_statement(
    data: StatementImport,
    user: CurrentUser,
    service: StatementServiceDep,
    idempotency_key: Annotated[
        UUID, Header(alias="Idempotency-Key", description="Ключ подготовки на 24 часа")
    ],
) -> StatementResponse:
    """Импортировать по внешнему GUID без создания мастер-ведомости в ЛКС."""
    return await service.prepare(user, data, idempotency_key)


@router.get("/{statement_id}", response_model=StatementResponse, summary="Получить ведомость")
async def get_statement(
    statement_id: UUID, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Получить сохранённые строки выбранной ведомости."""
    return await service.get(user, statement_id)


@router.get(
    "/{statement_id}/pdf",
    response_class=Response,
    responses={
        200: {
            "description": "Бинарный PDF",
            "content": {PDF_MEDIA: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    summary="Скачать ведомость в PDF",
)
async def download_statement_pdf(
    statement_id: UUID, user: CurrentUser, service: StatementServiceDep
) -> Response:
    """Проверить актуальные права и выдать PDF с кириллицей."""
    return Response(
        await service.export(user, statement_id, "pdf"),
        media_type=PDF_MEDIA,
        headers={
            "Content-Disposition": f'attachment; filename="statement-{statement_id}.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get(
    "/{statement_id}/excel",
    response_class=Response,
    responses={
        200: {
            "description": "Бинарный XLSX",
            "content": {XLSX_MEDIA: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    summary="Скачать ведомость в Excel",
)
async def download_statement_excel(
    statement_id: UUID, user: CurrentUser, service: StatementServiceDep
) -> Response:
    """Проверить актуальные права и выдать технический шаблон XLSX."""
    return Response(
        await service.export(user, statement_id, "xlsx"),
        media_type=XLSX_MEDIA,
        headers={
            "Content-Disposition": f'attachment; filename="statement-{statement_id}.xlsx"',
            "Cache-Control": "private, no-store",
        },
    )


@router.patch(
    "/{statement_id}", response_model=StatementResponse, summary="Заполнить разрешённые поля ведомости"
)
async def fill_statement(
    statement_id: UUID, data: StatementMutation, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Применить поля только через согласованную политику."""
    return await service.mutate(user, statement_id, "fill", data)


@router.post(
    "/{statement_id}/refresh-rating",
    response_model=StatementResponse,
    summary="Явно обновить рейтинг и применимые итоги ведомости",
)
async def refresh_statement_rating(
    statement_id: UUID, data: StatementMutation, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Запросить применимый расчёт без фоновой подмены сохранённых итогов."""
    return await service.mutate(user, statement_id, "refresh_rating", data)


@router.post("/{statement_id}/submit", response_model=StatementResponse, summary="Зафиксировать ведомость")
async def submit_statement(
    statement_id: UUID, data: StatementMutation, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Отделить фиксацию от подписи и закрытия."""
    return await service.mutate(user, statement_id, "submit", data)


@router.post(
    "/{statement_id}/sign",
    response_model=StatementResponse,
    summary="Подписать ведомость через согласованный адаптер",
)
async def sign_statement(
    statement_id: UUID, data: StatementMutation, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Применить подпись либо явно обозначенный stub без закрытия."""
    return await service.mutate(user, statement_id, "sign", data)


@router.post("/{statement_id}/close", response_model=StatementResponse, summary="Закрыть ведомость")
async def close_statement(
    statement_id: UUID, data: StatementMutation, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Проверить роль и согласованные условия закрытия под блокировкой дисциплины."""
    return await service.mutate(user, statement_id, "close", data)


@router.post(
    "/{statement_id}/return", response_model=StatementResponse, summary="Вернуть фиксацию на исправление"
)
async def return_statement(
    statement_id: UUID, data: StatementRevisionRequest, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Проверить полномочие УО и сохранить основание нового черновика."""
    return await service.revise(user, statement_id, "return", data)


@router.post(
    "/{statement_id}/annul", response_model=StatementResponse, summary="Аннулировать подписанную редакцию"
)
async def annul_statement(
    statement_id: UUID, data: StatementRevisionRequest, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Архивировать подпись и открыть новую локальную редакцию по полномочию УО."""
    return await service.revise(user, statement_id, "annul", data)


@router.post(
    "/{statement_id}/reopen", response_model=StatementResponse, summary="Повторно открыть учебный период"
)
async def reopen_statement(
    statement_id: UUID, data: StatementRevisionRequest, user: CurrentUser, service: StatementServiceDep
) -> StatementResponse:
    """Требовать полномочие руководителя, причину и неизменяемый архив закрытой редакции."""
    return await service.revise(user, statement_id, "reopen", data)


@router.get(
    "/{statement_id}/versions",
    response_model=list[StatementVersionInfo],
    summary="Получить историю редакций ведомости",
)
async def list_statement_versions(
    statement_id: UUID, user: CurrentUser, service: StatementServiceDep
) -> list[StatementVersionInfo]:
    """Ограничить каждую архивную редакцию актуальной областью пользователя."""
    return await service.versions(user, statement_id)


@router.get(
    "/{statement_id}/versions/{revision}",
    response_model=StatementResponse,
    summary="Получить архивную редакцию ведомости",
)
async def get_statement_version(
    statement_id: UUID,
    revision: Annotated[int, Path(ge=1, le=2147483647)],
    user: CurrentUser,
    service: StatementServiceDep,
) -> StatementResponse:
    """Прочитать точный снимок без изменения текущей редакции."""
    return await service.version(user, statement_id, revision)


@router.get(
    "/{statement_id}/versions/{revision}/pdf",
    response_class=Response,
    responses={
        200: {
            "description": "Бинарный PDF",
            "content": {PDF_MEDIA: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    summary="Выгрузить архивную редакцию PDF",
)
async def download_statement_version_pdf(
    statement_id: UUID,
    revision: Annotated[int, Path(ge=1, le=2147483647)],
    user: CurrentUser,
    service: StatementServiceDep,
) -> Response:
    """Проверить область архивного снимка при каждой бинарной выдаче."""
    return Response(
        await service.export_version(user, statement_id, revision, "pdf"),
        media_type=PDF_MEDIA,
        headers={"Cache-Control": "private, no-store"},
    )


@router.get(
    "/{statement_id}/versions/{revision}/excel",
    response_class=Response,
    responses={
        200: {
            "description": "Бинарный Excel",
            "content": {XLSX_MEDIA: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    summary="Выгрузить архивную редакцию Excel",
)
async def download_statement_version_excel(
    statement_id: UUID,
    revision: Annotated[int, Path(ge=1, le=2147483647)],
    user: CurrentUser,
    service: StatementServiceDep,
) -> Response:
    """Проверить область архивного снимка перед выгрузкой таблицы."""
    return Response(
        await service.export_version(user, statement_id, revision, "xlsx"),
        media_type=XLSX_MEDIA,
        headers={"Cache-Control": "private, no-store"},
    )


@router.post(
    "/{statement_id}/exports",
    response_model=StatementFileResponse,
    status_code=201,
    summary="Создать файл и ссылку на 15 минут",
)
async def create_statement_export(
    statement_id: UUID, data: StatementExportRequest, user: CurrentUser, service: StatementServiceDep
) -> StatementFileResponse:
    """Проверить область при каждой новой выдаче и подтвердить сохранность файла."""
    return await service.create_file(user, statement_id, data)


_file_key = APIKeyQuery(name="token", scheme_name="statementFileToken", auto_error=False)


def file_capability(token: Annotated[str | None, Security(_file_key)]) -> str:
    """Получить отдельный краткоживущий files-токен без подмены bearer пользователя."""
    if token is None or not 40 <= len(token) <= 100:
        raise ApiError(404, "statement_file_not_found", "Файл не найден")
    return token


@router.get(
    "/files/{file_id}",
    response_class=Response,
    summary="Прочитать файл по ограниченной ссылке",
    responses={
        200: {
            "description": "Сохранённый PDF или XLSX",
            "content": {
                media: {"schema": {"type": "string", "format": "binary"}} for media in (PDF_MEDIA, XLSX_MEDIA)
            },
        },
        410: {**_ERRORS[404], "description": "Срок ссылки истёк"},
    },
)
async def get_statement_file(
    file_id: UUID, token: Annotated[str, Depends(file_capability)], service: StatementServiceDep
) -> Response:
    """Выдать неизменяемый файл по capability до истечения исходных 900 секунд."""
    content, media_type = await service.download_file(file_id, token)
    return Response(content, media_type=media_type, headers={"Cache-Control": "private, no-store"})
