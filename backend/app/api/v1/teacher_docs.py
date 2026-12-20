"""Личные документы преподавателя и вложения с контролем владельца."""

from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.integrations.teacher_doc_files import TeacherDocFiles, get_teacher_doc_files
from app.schemas.teacher_docs import (
    AttachmentCreate,
    AttachmentResult,
    AttachmentUpload,
    DocArchiveResult,
    DocCreate,
    DocList,
    DocPatch,
    DocResult,
    DocStatus,
)
from app.services.teacher_docs import TeacherDocsService


async def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/teacher-docs",
    tags=["Teacher documents"],
    dependencies=[Depends(_no_store)],
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректный запрос"),
            (401, "Требуется аутентификация"),
            (403, "Нет прав на документ"),
            (404, "Документ или вложение не найдены"),
            (409, "Документ или файл в неподходящем состоянии"),
            (413, "Вложение превышает допустимый размер"),
            (503, "Зависимость недоступна"),
        )
    },
)


def get_teacher_docs_service(
    session: LksSessionDep,
    access: AccessClientDep,
    files: Annotated[TeacherDocFiles, Depends(get_teacher_doc_files)],
) -> TeacherDocsService:
    """Собрать сервис из общих зависимостей запроса."""
    return TeacherDocsService(session, access, files)


ServiceDep = Annotated[TeacherDocsService, Depends(get_teacher_docs_service)]


@router.post("", status_code=201, operation_id="createTeacherDoc", summary="Создать свой документ")
async def create(data: DocCreate, user: CurrentUser, service: ServiceDep) -> DocResult:
    """Создать черновик от имени текущего преподавателя."""
    return await service.create(user, data)


@router.get("", operation_id="listTeacherDocs", summary="Получить свои документы")
async def listing(
    user: CurrentUser,
    service: ServiceDep,
    status: DocStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: UUID | None = None,
) -> DocList:
    """Получить страницу собственных документов с необязательным фильтром состояния."""
    return await service.list(user, status, limit, cursor)


@router.get("/{doc_id}", operation_id="getTeacherDoc", summary="Прочитать свой документ")
async def detail(doc_id: UUID, user: CurrentUser, service: ServiceDep) -> DocResult:
    """Прочитать карточку и метаданные вложений своего документа."""
    return await service.get(user, doc_id)


@router.patch("/{doc_id}", operation_id="patchTeacherDoc", summary="Изменить свой черновик")
async def patch(doc_id: UUID, data: DocPatch, user: CurrentUser, service: ServiceDep) -> DocResult:
    """Изменить тип или заголовок без смены владельца и статуса."""
    return await service.patch(user, doc_id, data)


@router.post(
    "/{doc_id}/archive", operation_id="archiveTeacherDoc", summary="Архивировать свой завершённый документ"
)
async def archive(doc_id: UUID, user: CurrentUser, service: ServiceDep) -> DocArchiveResult:
    """Перевести согласованный или отклонённый документ в личный архив."""
    return await service.archive(user, doc_id)


@router.post(
    "/{doc_id}/attachments",
    status_code=201,
    operation_id="createTeacherDocAttachment",
    summary="Получить форму загрузки вложения",
)
async def attachment(
    doc_id: UUID, data: AttachmentCreate, user: CurrentUser, service: ServiceDep
) -> AttachmentUpload:
    """Создать параметры вложения и ограниченную S3-форму для своего черновика."""
    return await service.add_attachment(user, doc_id, data)


@router.post(
    "/{doc_id}/attachments/{file_id}/complete",
    operation_id="completeTeacherDocAttachment",
    summary="Подтвердить загрузку вложения",
)
async def complete(doc_id: UUID, file_id: UUID, user: CurrentUser, service: ServiceDep) -> AttachmentResult:
    """Проверить загруженные байты и сохранить защищённую копию файла."""
    return await service.complete_attachment(user, doc_id, file_id)


@router.delete(
    "/{doc_id}/attachments/{file_id}",
    status_code=204,
    operation_id="removeTeacherDocAttachment",
    summary="Удалить вложение из черновика",
)
async def remove(doc_id: UUID, file_id: UUID, user: CurrentUser, service: ServiceDep) -> Response:
    """Удалить связь вложения со своим черновиком."""
    await service.remove_attachment(user, doc_id, file_id)
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@router.get(
    "/{doc_id}/attachments/{file_id}/file",
    operation_id="downloadTeacherDocAttachment",
    summary="Скачать своё подтверждённое вложение",
    response_class=Response,
    responses={
        200: {
            "description": "Подтверждённое вложение",
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def download(doc_id: UUID, file_id: UUID, user: CurrentUser, service: ServiceDep) -> Response:
    """Выдать файл вложением после авторизации и успешной записи аудита."""
    content, item = await service.download(user, doc_id, file_id)
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{item.id}\"; filename*=UTF-8''{quote(item.filename, safe='')}"
            ),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
