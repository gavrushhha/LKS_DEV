"""HTTP-операции с шаблонами и студенческими заявками."""

import asyncio
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Request, Response
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.logging import get_logger
from app.core.student_request_deps import StudentRequestServiceDep
from app.domain.student_requests import RequestStatus
from app.integrations.request_edo import prepare_stub
from app.integrations.statement_contracts import StatementFiles
from app.models.student_requests import RequestAttachment
from app.schemas.student_requests import (
    RequestCreate,
    RequestResponse,
    RequestUpdate,
    StudyCertificateCreate,
    TemplateResponse,
    TransitionRequest,
)
from app.services.student_requests import STAFF, student_id, validate_pdf

_ERROR_DESCRIPTIONS = {
    400: "Некорректные параметры запроса",
    401: "Требуется аутентификация",
    403: "Нет доступа",
    404: "Ресурс не найден",
    409: "Конфликт состояния",
    413: "Файл превышает допустимый размер",
    415: "Неподдерживаемый тип файла",
    422: "Некорректные данные или файл",
    503: "Обязательная зависимость недоступна",
}


def _errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    """Описать фактические ответы RFC 9457 для маршрута."""
    return {
        code: {
            "description": _ERROR_DESCRIPTIONS[code],
            "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code in codes
    }


router = APIRouter(tags=["Student requests"], responses=_errors(400, 401, 403, 503))
MAX_FILE_BYTES = 10 * 1024 * 1024
PDF_MEDIA_TYPE = "application/pdf"
logger = get_logger(__name__)


@router.get("/request-templates", response_model=list[TemplateResponse])
async def templates(user: CurrentUser, service: StudentRequestServiceDep) -> object:
    """Получить активные шаблоны, доступные студенту."""
    return await service.templates(user)


@router.post("/student-requests", status_code=201, response_model=RequestResponse, responses=_errors(404))
async def create(data: RequestCreate, user: CurrentUser, service: StudentRequestServiceDep) -> object:
    """Создать личный черновик по разрешённому шаблону."""
    return await service.create(user, data.template_id, data.answers)


@router.post(
    "/certificates/study", status_code=201, response_model=RequestResponse, responses=_errors(404, 422)
)
async def create_study(
    data: StudyCertificateCreate, user: CurrentUser, service: StudentRequestServiceDep
) -> object:
    """Создать черновик справки на общем движке заявок."""
    student_id(user)
    await service.authorize(user, "request_template", str(data.template_id), "read")
    template = await service.repo.template(data.template_id)
    if template is None or template.kind != "study_certificate":
        raise ApiError(404, "template_not_found", "Шаблон справки не найден")
    if data.delivery == "paper" and not (data.pickup_location or "").strip():
        raise ApiError(422, "pickup_location_required", "Укажите место выдачи")
    answers: dict[str, str] = {"delivery": data.delivery}
    if data.pickup_location is not None:
        answers["pickup_location"] = data.pickup_location.strip()
    return await service.create(user, data.template_id, answers)


@router.get("/student-requests", response_model=list[RequestResponse])
async def own_requests(user: CurrentUser, service: StudentRequestServiceDep) -> object:
    """Получить собственные заявки с повторной проверкой доступа."""
    items = await service.repo.own_requests(student_id(user))
    result = []
    for item in items:
        if await service.access.has_access(user.id, "student_request", str(item.id), "read"):
            result.append(item)
    return result


@router.get("/student-requests/queue", response_model=list[RequestResponse])
async def queue(scope_id: str, user: CurrentUser, service: StudentRequestServiceDep) -> object:
    """Получить очередь только после серверной проверки указанной области."""
    if not set(user.roles) & STAFF:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await service.authorize(user, "student_request", scope_id, "read")
    return await service.repo.scoped_requests(scope_id)


@router.get("/student-requests/{request_id}", response_model=RequestResponse, responses=_errors(404))
async def get_request(request_id: UUID, user: CurrentUser, service: StudentRequestServiceDep) -> object:
    """Получить заявку после проверки владельца или области сотрудника."""
    return await service.get(user, request_id)


@router.patch("/student-requests/{request_id}", response_model=RequestResponse, responses=_errors(404, 409))
async def update(
    request_id: UUID, data: RequestUpdate, user: CurrentUser, service: StudentRequestServiceDep
) -> object:
    """Заменить ответы собственного черновика."""
    item = await service.get(user, request_id, lock=True)
    if student_id(user) != item.student_id:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await service.authorize(user, "student_request", str(item.id), "write")
    if item.status != RequestStatus.DRAFT:
        raise ApiError(409, "request_not_draft", "Заявка уже отправлена")
    item.answers, item.updated_at = data.answers, datetime.now(UTC)
    await service.repo.session.commit()
    await service.repo.session.refresh(item)
    return item


@router.delete("/student-requests/{request_id}", status_code=204, responses=_errors(404, 409))
async def delete(request_id: UUID, user: CurrentUser, service: StudentRequestServiceDep) -> Response:
    """Удалить только собственный черновик."""
    item = await service.get(user, request_id, lock=True)
    if student_id(user) != item.student_id:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await service.authorize(user, "student_request", str(item.id), "delete")
    if item.status != RequestStatus.DRAFT:
        raise ApiError(409, "request_not_draft", "Заявка уже отправлена")
    await service.repo.session.delete(item)
    await service.repo.session.commit()
    return Response(status_code=204)


@router.post(
    "/student-requests/{request_id}/submit", response_model=RequestResponse, responses=_errors(404, 409, 422)
)
async def submit(request_id: UUID, user: CurrentUser, service: StudentRequestServiceDep) -> object:
    """Отправить заполненную заявку на обработку."""
    return await service.change(user, await service.get(user, request_id, lock=True), RequestStatus.ACCEPTED)


@router.post(
    "/student-requests/{request_id}/transition", response_model=RequestResponse, responses=_errors(404, 409)
)
async def transition(
    request_id: UUID, data: TransitionRequest, user: CurrentUser, service: StudentRequestServiceDep
) -> object:
    """Перевести заявку в следующее состояние обработки."""
    return await service.change(user, await service.get(user, request_id, lock=True), data.status)


@router.post(
    "/student-requests/{request_id}/attachments",
    status_code=201,
    responses=_errors(404, 409, 413, 415, 422),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {PDF_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def upload_result(
    request_id: UUID, request: Request, user: CurrentUser, service: StudentRequestServiceDep
) -> dict[str, str]:
    """Сохранить PDF результата в закрытом хранилище для обработки заявки."""
    item = await service.get(user, request_id, lock=True)
    if not set(user.roles) & STAFF:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await service.authorize(user, "student_request", item.scope_id, "write")
    if item.status != RequestStatus.IN_PROGRESS:
        raise ApiError(409, "request_not_in_progress", "Заявка не находится в работе")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != PDF_MEDIA_TYPE:
        raise ApiError(415, "unsupported_media_type", "Допускается только PDF")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_FILE_BYTES:
            raise ApiError(413, "file_too_large", "Файл превышает допустимый размер")
        content.extend(chunk)
    await asyncio.to_thread(validate_pdf, bytes(content))
    storage = cast(StatementFiles | None, getattr(request.app.state, "statement_files", None))
    if storage is None:
        raise ApiError(503, "request_files_unavailable", "Хранилище файлов не настроено")
    remove = getattr(storage, "delete", None)
    if not callable(remove):
        raise ApiError(503, "request_files_unavailable", "Очистка файлов не настроена")
    attachment_id = uuid4()
    key = f"student-requests/{request_id}/{attachment_id}.pdf"
    commit_started = False
    put_task = asyncio.create_task(storage.put(key, bytes(content), PDF_MEDIA_TYPE))
    try:
        await asyncio.shield(put_task)
        service.repo.session.add(
            RequestAttachment(
                id=attachment_id,
                request_id=request_id,
                object_key=key,
                filename="document.pdf",
                media_type=PDF_MEDIA_TYPE,
                size=len(content),
            )
        )
        commit_started = True
        await service.repo.session.commit()
    except (Exception, asyncio.CancelledError) as error:
        if not put_task.done():
            try:
                await asyncio.shield(put_task)
            except Exception as exc:
                logger.warning("request_file_store_incomplete", error_type=type(exc).__name__)
        cleanup_safe = not commit_started
        if commit_started:
            try:
                await service.repo.session.rollback()
                # Ошибка целостности подтверждает откат. При потере ответа commit
                # результат может быть неизвестен даже после повторного чтения.
                cleanup_safe = isinstance(error, IntegrityError) and not error.connection_invalidated
            except Exception as exc:
                logger.warning("request_file_rollback_failed", error_type=type(exc).__name__)
            if not cleanup_safe:
                logger.warning("request_file_commit_unknown", error_type=type(error).__name__)
        if cleanup_safe:
            try:
                await asyncio.shield(remove(key))
            except Exception as exc:
                logger.warning("request_file_cleanup_failed", error_type=type(exc).__name__)
        raise
    return {"id": str(attachment_id)}


@router.get(
    "/student-requests/{request_id}/attachments/{attachment_id}",
    response_class=Response,
    responses={
        200: {
            "description": "Бинарный PDF",
            "content": {PDF_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
        },
        **_errors(404, 409),
    },
)
async def download_result(
    request_id: UUID,
    attachment_id: UUID,
    request: Request,
    user: CurrentUser,
    service: StudentRequestServiceDep,
) -> Response:
    """Выдать сохранённый результат после актуальной проверки прав."""
    item = await service.get(user, request_id, fresh_access=True)
    if item.status not in (RequestStatus.READY, RequestStatus.ISSUED):
        raise ApiError(409, "request_not_ready", "Результат ещё не готов")
    attachment = await service.repo.attachment(request_id, attachment_id)
    if attachment is None:
        raise ApiError(404, "attachment_not_found", "Файл не найден")
    storage = cast(StatementFiles | None, getattr(request.app.state, "statement_files", None))
    if storage is None:
        raise ApiError(503, "request_files_unavailable", "Хранилище файлов не настроено")
    return Response(
        await storage.get(attachment.object_key),
        media_type=PDF_MEDIA_TYPE,
        headers={
            "Content-Disposition": 'attachment; filename="document.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/student-requests/{request_id}/attachments", responses=_errors(404, 409))
async def list_results(
    request_id: UUID,
    user: CurrentUser,
    service: StudentRequestServiceDep,
) -> list[dict[str, str]]:
    """Перечислить готовые документы доступной заявки."""
    item = await service.get(user, request_id)
    if item.status not in (RequestStatus.READY, RequestStatus.ISSUED):
        raise ApiError(409, "request_not_ready", "Результат ещё не готов")
    return [
        {"id": str(file.id), "filename": file.filename} for file in await service.repo.attachments(item.id)
    ]


@router.post("/student-requests/{request_id}/edo", responses=_errors(404))
async def edo_stub(
    request_id: UUID,
    user: CurrentUser,
    service: StudentRequestServiceDep,
) -> dict[str, str]:
    """Проверить доступ к заглушке ЭДО без реальной отправки."""
    item = await service.get(user, request_id)
    if not set(user.roles) & STAFF:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await service.authorize(user, "student_request", item.scope_id, "write")
    return prepare_stub(item.id, enabled=settings.request_edo_enabled)
