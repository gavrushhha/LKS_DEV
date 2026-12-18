"""Создание работ и выдача ссылок на версии файлов."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]
from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.lks_db import LksSessionDep
from app.core.thesis_cursors import ThesisCursorsDep
from app.events.outbox import publish
from app.events.types import THESIS_ADMITTED, THESIS_REVIEWED, THESIS_SUBMITTED
from app.models.journal import AuditRecord
from app.models.thesis import ThesisReview, ThesisVersion, ThesisWork

_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, description in (
        (400, "Некорректные параметры или тело запроса"),
        (401, "Требуется аутентификация"),
        (403, "Недостаточно прав"),
        (404, "Работа или версия не найдена"),
        (409, "Файл отсутствует или версия уже загружена"),
        (422, "Некорректные данные или недопустимое состояние"),
        (503, "Зависимость недоступна"),
    )
}
router = APIRouter(prefix="/theses", tags=["Theses"], responses=_ERRORS)


class WorkCreate(BaseModel):
    """Данные для создания работы студента."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["course", "vkr"]
    student_id: UUID
    supervisor_id: UUID


class WorkResult(WorkCreate):
    """Карточка работы."""

    id: UUID
    status: str
    admitted_at: datetime | None = None


class ReviewCreate(BaseModel):
    """Решение по загруженной версии."""

    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=10000, pattern=r"^[^\x00]+$")
    decision: Literal["approve", "rework", "reject"]


class ReviewResult(BaseModel):
    """Сохранённая рецензия и новое состояние работы."""

    id: UUID
    version_id: UUID
    author_id: UUID
    body: str
    decision: str
    status: str


class ReworkFeedback(BaseModel):
    """Замечания к отправленной версии при текущем возврате на доработку."""

    version_id: UUID
    decision: Literal["rework"]
    body: str


class VersionResult(BaseModel):
    """Запись о версии работы."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    work_id: UUID
    n: int
    file_id: UUID
    uploaded_at: datetime | None


class UploadResult(BaseModel):
    """Версия и параметры загрузки с защитой от перезаписи."""

    version: VersionResult
    upload_url: str
    headers: dict[str, str]
    expires_in: int


class DownloadResult(BaseModel):
    """Временная ссылка на скачивание файла."""

    download_url: str
    expires_in: int


async def _check(
    user: CurrentUser, access: AccessClientDep, resource: str, resource_id: UUID, action: str
) -> None:
    if not await access.has_access(user.id, resource, str(resource_id), action):
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")


def _s3_client() -> Any:
    if not (
        settings.thesis_s3_bucket
        and settings.thesis_s3_access_key.get_secret_value()
        and settings.thesis_s3_secret_key.get_secret_value()
    ):
        raise ApiError(503, "thesis_files_unavailable", "Хранилище работ не настроено")
    client = boto3.client(
        "s3",
        endpoint_url=settings.thesis_s3_endpoint_url or None,
        region_name=settings.thesis_s3_region,
        aws_access_key_id=settings.thesis_s3_access_key.get_secret_value(),
        aws_secret_access_key=settings.thesis_s3_secret_key.get_secret_value(),
        config=Config(signature_version="s3v4", connect_timeout=2, read_timeout=5),
    )
    return client


def _sign(method: str, file_id: UUID) -> str:
    client = _s3_client()
    try:
        params = {"Bucket": settings.thesis_s3_bucket, "Key": f"theses/{file_id}"}
        if method == "put_object":
            params["IfNoneMatch"] = "*"
        return str(client.generate_presigned_url(method, Params=params, ExpiresIn=900))
    except (BotoCoreError, ClientError) as exc:
        raise ApiError(503, "thesis_files_unavailable", "Хранилище работ недоступно") from exc
    finally:
        client.close()


def _confirm_object(file_id: UUID) -> None:
    """Проверить наличие загруженного объекта перед подтверждением версии."""
    client = _s3_client()
    try:
        client.head_object(Bucket=settings.thesis_s3_bucket, Key=f"theses/{file_id}")
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            raise ApiError(409, "thesis_file_missing", "Файл ещё не загружен") from exc
        raise ApiError(503, "thesis_files_unavailable", "Хранилище работ недоступно") from exc
    except BotoCoreError as exc:
        raise ApiError(503, "thesis_files_unavailable", "Хранилище работ недоступно") from exc
    finally:
        client.close()


@router.post("", response_model=WorkResult, status_code=201)
async def create_work(
    payload: WorkCreate, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> WorkResult:
    """Создать работу при подтверждённой принадлежности студента."""
    if "student" not in user.roles:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await _check(user, access, "student", payload.student_id, "thesis_create")
    work = ThesisWork(
        id=uuid4(),
        type=payload.type,
        student_id=payload.student_id,
        supervisor_id=payload.supervisor_id,
        status="draft",
    )
    session.add(work)
    await session.commit()
    return WorkResult(id=work.id, status=work.status, **payload.model_dump())


async def _work(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep, *, write: bool = False
) -> ThesisWork:
    work = await session.scalar(
        select(ThesisWork).where(ThesisWork.id == work_id).with_for_update()
        if write
        else select(ThesisWork).where(ThesisWork.id == work_id)
    )
    if work is None:
        raise ApiError(404, "thesis_not_found", "Работа не найдена")
    if write:
        if "student" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Недостаточно прав")
        await _check(user, access, "student", work.student_id, "thesis_create")
        return work
    if "student" in user.roles and await access.has_access(
        user.id, "student", str(work.student_id), "thesis_create"
    ):
        return work
    if not set(user.roles) & {"teacher", "reviewer", "admin"}:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    await _check(user, access, "thesis_work", work.id, "read")
    return work


@router.get("/{work_id}", response_model=WorkResult, summary="Получить карточку работы")
async def get_work(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> WorkResult:
    """Получить карточку работы при подтверждённом доступе к ней."""
    work = await _work(work_id, user, access, session)
    return WorkResult.model_validate(work, from_attributes=True)


@router.get(
    "/{work_id}/rework-feedback",
    response_model=ReworkFeedback,
    summary="Получить текущие замечания по доработке",
    responses={
        200: {"headers": {"Cache-Control": {"schema": {"type": "string"}}}},
        404: {
            "description": "Работа или текущие замечания не найдены",
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        },
    },
)
async def get_rework_feedback(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep, response: Response
) -> ReworkFeedback:
    """Выдать студенту-владельцу замечания только по текущему возврату на доработку."""
    if "student" not in user.roles:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    # Все переходы блокируют ту же работу. До завершения чтения повторная отправка подождёт.
    work = await _locked_work(work_id, session)
    await _check(user, access, "student", work.student_id, "thesis_create")
    missing = ApiError(404, "thesis_feedback_not_found", "Текущие замечания не найдены")
    if work.status != "rework" or work.admitted_at is not None or work.submitted_version_id is None:
        raise missing

    transitions = (
        await session.scalars(
            select(AuditRecord)
            .where(AuditRecord.entity == "thesis_work", AuditRecord.entity_id == work.id)
            .order_by(AuditRecord.created_at.desc())
            .limit(2)
        )
    ).all()
    if not transitions or len(transitions) == 2 and transitions[0].created_at == transitions[1].created_at:
        raise missing
    transition = transitions[0]
    if (
        transition.action != "review"
        or transition.before not in ({"status": "submitted"}, {"status": "in_review"})
        or not isinstance(transition.after, dict)
        or transition.after.get("status") != "rework"
    ):
        raise missing

    # После отправленной версии возможна новая загрузка, но не новое решение.
    submitted = aliased(ThesisVersion)
    submitted_number = (
        select(submitted.n)
        .where(
            submitted.id == work.submitted_version_id,
            submitted.work_id == work.id,
            submitted.uploaded_at.is_not(None),
        )
        .scalar_subquery()
    )
    reviews = (
        await session.scalars(
            select(ThesisReview)
            .join(ThesisVersion, ThesisVersion.id == ThesisReview.version_id)
            .where(ThesisVersion.work_id == work.id, ThesisVersion.n >= submitted_number)
            .limit(2)
        )
    ).all()
    if (
        len(reviews) != 1
        or reviews[0].version_id != work.submitted_version_id
        or reviews[0].decision != "rework"
        or reviews[0].author_id != transition.actor_id
    ):
        raise missing
    # В прежнем формате аудит хранил только статус. Частичную или неверную привязку не принимаем.
    if transition.after not in (
        {"status": "rework"},
        {"status": "rework", "version_id": str(reviews[0].version_id), "review_id": str(reviews[0].id)},
    ):
        raise missing
    response.headers["Cache-Control"] = "private, no-store"
    return ReworkFeedback(version_id=reviews[0].version_id, decision="rework", body=reviews[0].body)


@router.post("/{work_id}/versions", response_model=UploadResult, status_code=201)
async def create_version(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> UploadResult:
    """Зарезервировать новую версию и выдать ссылку для загрузки без перезаписи."""
    work = await _work(work_id, user, access, session, write=True)
    if work.status in {"admitted", "defended"}:
        raise ApiError(422, "thesis_version_forbidden", "Добавление версии после допуска запрещено")
    number = (
        await session.scalar(select(func.max(ThesisVersion.n)).where(ThesisVersion.work_id == work_id)) or 0
    ) + 1
    file_id = uuid4()
    url = await asyncio.to_thread(_sign, "put_object", file_id)
    version = ThesisVersion(id=uuid4(), work_id=work_id, n=number, file_id=file_id)
    session.add(version)
    await session.flush()
    result = UploadResult(
        version=VersionResult.model_validate(version),
        upload_url=url,
        headers={"If-None-Match": "*"},
        expires_in=900,
    )
    await session.commit()
    return result


@router.post("/{work_id}/versions/{version_id}/upload-url", response_model=UploadResult)
async def refresh_upload_url(
    work_id: UUID, version_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> UploadResult:
    """Повторно выдать ссылку на незавершённую загрузку владельцу работы."""
    work = await _work(work_id, user, access, session, write=True)
    if work.status in {"admitted", "defended"}:
        raise ApiError(422, "thesis_version_forbidden", "Добавление версии после допуска запрещено")
    version = await session.scalar(
        select(ThesisVersion).where(ThesisVersion.id == version_id, ThesisVersion.work_id == work_id)
    )
    if version is None:
        raise ApiError(404, "thesis_version_not_found", "Версия не найдена")
    if version.uploaded_at is not None:
        raise ApiError(409, "thesis_version_uploaded", "Файл версии уже загружен")
    url = await asyncio.to_thread(_sign, "put_object", version.file_id)
    return UploadResult(
        version=VersionResult.model_validate(version),
        upload_url=url,
        headers={"If-None-Match": "*"},
        expires_in=900,
    )


@router.post("/{work_id}/versions/{version_id}/confirm", response_model=VersionResult)
async def confirm_version(
    work_id: UUID, version_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> VersionResult:
    """Подтвердить версию только после проверки наличия объекта в S3."""
    work = await _work(work_id, user, access, session, write=True)
    version = await session.scalar(
        select(ThesisVersion).where(ThesisVersion.id == version_id, ThesisVersion.work_id == work_id)
    )
    if version is None:
        raise ApiError(404, "thesis_version_not_found", "Версия не найдена")
    if version.uploaded_at is not None:
        return VersionResult.model_validate(version)
    if work.status in {"admitted", "defended"}:
        raise ApiError(422, "thesis_version_forbidden", "Добавление версии после допуска запрещено")
    await asyncio.to_thread(_confirm_object, version.file_id)
    version.uploaded_at = datetime.now(UTC)
    result = VersionResult.model_validate(version)
    await session.commit()
    return result


@router.get("/{work_id}/versions", response_model=list[VersionResult])
async def list_versions(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> list[VersionResult]:
    """Получить историю версий доступной работы."""
    await _work(work_id, user, access, session)
    versions = await session.scalars(
        select(ThesisVersion)
        .where(ThesisVersion.work_id == work_id, ThesisVersion.uploaded_at.is_not(None))
        .order_by(ThesisVersion.n)
    )
    return [VersionResult.model_validate(version) for version in versions]


@router.get("/{work_id}/versions/{version_id}/download", response_model=DownloadResult)
async def download_version(
    work_id: UUID, version_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> DownloadResult:
    """Выдать ссылку на скачивание после проверки доступа к работе."""
    await _work(work_id, user, access, session)
    version = await session.scalar(
        select(ThesisVersion).where(ThesisVersion.id == version_id, ThesisVersion.work_id == work_id)
    )
    if version is None:
        raise ApiError(404, "thesis_version_not_found", "Версия не найдена")
    if version.uploaded_at is None:
        raise ApiError(404, "thesis_version_not_found", "Версия не найдена")
    return DownloadResult(
        download_url=await asyncio.to_thread(_sign, "get_object", version.file_id), expires_in=900
    )


_SCAN_LIMIT = 200
_ScanToken = Annotated[str, Field(pattern=r"^scan:[0-9a-f]{32}$")]


class ThesisList(BaseModel):
    """Страница доступных работ."""

    items: list[WorkResult]
    next_cursor: UUID | _ScanToken | None = Field(
        description="Передайте курсор без изменений даже после пустой страницы. null означает конец списка."
    )


@router.get("", response_model=ThesisList)
async def list_works(
    user: CurrentUser,
    access: AccessClientDep,
    session: LksSessionDep,
    cursors: ThesisCursorsDep,
    role: Literal["student", "supervisor"],
    status: Literal[
        "draft", "submitted", "in_review", "rework", "approved", "admitted", "defended", "rejected"
    ]
    | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: Annotated[
        UUID | _ScanToken | None,
        Query(
            description=(
                "Передайте next_cursor с теми же ролью и статусом. Курсор scan: действует 15 минут. "
                "При истечении срока (400) начните сначала. Если Redis недоступен, операция с ним вернёт 503."
            ),
        ),
    ] = None,
) -> ThesisList:
    """Получить страницу работ только в подтверждённой области доступа."""
    if role == "student" and "student" not in user.roles:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    if role == "supervisor" and "teacher" not in user.roles and "admin" not in user.roles:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    position = await cursors.resolve(cursor, user.id, role, status) if isinstance(cursor, str) else cursor
    query = select(ThesisWork).order_by(ThesisWork.id).limit(_SCAN_LIMIT + 1)
    if position is not None:
        query = query.where(ThesisWork.id > position)
    if status is not None:
        query = query.where(ThesisWork.status == status)
    batch = (await session.scalars(query)).all()
    items: list[WorkResult] = []
    for work in batch[:_SCAN_LIMIT]:
        if role == "student":
            allowed = await access.has_access(user.id, "student", str(work.student_id), "thesis_create")
        else:
            allowed = await access.has_access(user.id, "thesis_work", str(work.id), "read")
        if allowed:
            if len(items) == limit:
                return ThesisList(items=items, next_cursor=items[-1].id)
            items.append(WorkResult.model_validate(work, from_attributes=True))

    # Позиция может указывать на чужую работу. Её ID хранится только на сервере.
    next_cursor = None
    if len(batch) > _SCAN_LIMIT:
        next_cursor = await cursors.save(batch[_SCAN_LIMIT - 1].id, user.id, role, status)
    return ThesisList(items=items, next_cursor=next_cursor)


async def _locked_work(work_id: UUID, session: LksSessionDep) -> ThesisWork:
    work = await session.scalar(select(ThesisWork).where(ThesisWork.id == work_id).with_for_update())
    if work is None:
        raise ApiError(404, "thesis_not_found", "Работа не найдена")
    return work


def _actor(user: CurrentUser) -> UUID:
    try:
        return UUID(user.id)
    except ValueError as exc:
        raise ApiError(
            503, "authentication_unavailable", "Идентификатор пользователя не подтверждён"
        ) from exc


def _audit(
    session: LksSessionDep,
    work: ThesisWork,
    user: CurrentUser,
    action: str,
    old: str,
    *,
    review: ThesisReview | None = None,
) -> None:
    after = {"status": work.status}
    if review is not None:
        after.update(version_id=str(review.version_id), review_id=str(review.id))
    session.add(
        AuditRecord(
            id=uuid4(),
            entity="thesis_work",
            entity_id=work.id,
            action=action,
            actor_id=_actor(user),
            before={"status": old},
            after=after,
            created_at=datetime.now(UTC),
        )
    )


@router.post("/{work_id}/submit", response_model=WorkResult)
async def submit_work(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> WorkResult:
    """Отправить последнюю загруженную версию на проверку."""
    work = await _work(work_id, user, access, session, write=True)
    if work.status not in {"draft", "rework", "approved", "submitted"}:
        raise ApiError(422, "thesis_invalid_status", "Работу нельзя отправить в текущем статусе")
    version = await session.scalar(
        select(ThesisVersion)
        .where(ThesisVersion.work_id == work_id, ThesisVersion.uploaded_at.is_not(None))
        .order_by(ThesisVersion.n.desc())
        .limit(1)
    )
    if version is None:
        raise ApiError(422, "thesis_no_version", "Сначала загрузите версию работы")
    if work.status == "submitted" and version.id == work.submitted_version_id:
        raise ApiError(422, "thesis_new_version_required", "Для повторной отправки загрузите новую версию")
    if work.status in {"rework", "approved"}:
        last_reviewed = await session.scalar(
            select(func.max(ThesisVersion.n))
            .join(ThesisReview, ThesisReview.version_id == ThesisVersion.id)
            .where(ThesisVersion.work_id == work_id)
        )
        if last_reviewed is None or version.n <= last_reviewed:
            raise ApiError(
                422, "thesis_new_version_required", "Для повторной отправки загрузите новую версию"
            )
    old = work.status
    work.status = "submitted"
    work.submitted_version_id = version.id
    _audit(session, work, user, "submit", old)
    await publish(
        session, THESIS_SUBMITTED, str(work.id), {"work_id": str(work.id), "version_id": str(version.id)}
    )
    await session.commit()
    return WorkResult(
        id=work.id,
        type=work.type,
        student_id=work.student_id,
        supervisor_id=work.supervisor_id,
        status=work.status,
        admitted_at=work.admitted_at,
    )


@router.post("/{work_id}/versions/{version_id}/reviews", response_model=ReviewResult, status_code=201)
async def create_review(
    work_id: UUID,
    version_id: UUID,
    payload: ReviewCreate,
    user: CurrentUser,
    access: AccessClientDep,
    session: LksSessionDep,
) -> ReviewResult:
    """Сохранить рецензию уполномоченного руководителя, рецензента или администратора."""
    if not set(user.roles) & {"teacher", "reviewer", "admin"}:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    work = await _locked_work(work_id, session)
    await _check(user, access, "thesis_work", work_id, "thesis_review")
    if work.status not in {"submitted", "in_review"}:
        raise ApiError(422, "thesis_invalid_status", "Работа не находится на проверке")
    version = await session.scalar(
        select(ThesisVersion)
        .where(ThesisVersion.work_id == work_id, ThesisVersion.uploaded_at.is_not(None))
        .order_by(ThesisVersion.n.desc())
        .limit(1)
    )
    if version is None or version.id != version_id or version.id != work.submitted_version_id:
        raise ApiError(
            422, "thesis_invalid_version", "Можно рецензировать только последнюю отправленную версию"
        )
    author = _actor(user)
    review = ThesisReview(
        id=uuid4(), version_id=version_id, author_id=author, body=payload.body, decision=payload.decision
    )
    old = work.status
    work.status = {"approve": "approved", "rework": "rework", "reject": "rejected"}[payload.decision]
    session.add(review)
    _audit(session, work, user, "review", old, review=review)
    await publish(
        session,
        THESIS_REVIEWED,
        str(work.id),
        {
            "work_id": str(work.id),
            "version_id": str(version.id),
            "review_id": str(review.id),
            "decision": payload.decision,
        },
    )
    result = ReviewResult(
        id=review.id,
        version_id=version_id,
        author_id=author,
        body=payload.body,
        decision=payload.decision,
        status=work.status,
    )
    await session.commit()
    return result


@router.post("/{work_id}/admit", response_model=WorkResult)
async def admit_work(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> WorkResult:
    """Допустить согласованную работу и атомарно записать событие."""
    if not set(user.roles) & {"teacher", "admin"}:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    work = await _locked_work(work_id, session)
    await _check(user, access, "thesis_work", work_id, "thesis_admit")
    if work.status != "approved":
        raise ApiError(422, "thesis_invalid_status", "Допустить можно только согласованную работу")
    latest = await session.scalar(
        select(ThesisVersion)
        .where(ThesisVersion.work_id == work_id, ThesisVersion.uploaded_at.is_not(None))
        .order_by(ThesisVersion.n.desc())
        .limit(1)
    )
    reviewed = await session.scalar(
        select(ThesisReview)
        .join(ThesisVersion, ThesisReview.version_id == ThesisVersion.id)
        .where(ThesisVersion.work_id == work_id, ThesisReview.decision == "approve")
        .order_by(ThesisVersion.n.desc())
        .limit(1)
    )
    if latest is None or reviewed is None or reviewed.version_id != latest.id:
        raise ApiError(422, "thesis_invalid_version", "Последняя версия работы не согласована")
    old = work.status
    work.status = "admitted"
    work.admitted_at = datetime.now(UTC)
    _audit(session, work, user, "admit", old)
    await publish(
        session,
        THESIS_ADMITTED,
        str(work.id),
        {"work_id": str(work.id), "admitted_at": work.admitted_at.isoformat()},
    )
    await session.commit()
    return WorkResult(
        id=work.id,
        type=work.type,
        student_id=work.student_id,
        supervisor_id=work.supervisor_id,
        status=work.status,
        admitted_at=work.admitted_at,
    )


@router.post("/{work_id}/admission:revoke", response_model=WorkResult)
async def revoke_admission(
    work_id: UUID, user: CurrentUser, access: AccessClientDep, session: LksSessionDep
) -> WorkResult:
    """Отменить допуск администратором с сохранением аудита."""
    if "admin" not in user.roles:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    work = await _locked_work(work_id, session)
    await _check(user, access, "thesis_work", work_id, "thesis_revoke_admission")
    if work.status != "admitted":
        raise ApiError(422, "thesis_invalid_status", "У работы нет действующего допуска")
    old = work.status
    work.status = "rework"
    work.admitted_at = None
    _audit(session, work, user, "revoke_admission", old)
    await session.commit()
    return WorkResult(
        id=work.id,
        type=work.type,
        student_id=work.student_id,
        supervisor_id=work.supervisor_id,
        status=work.status,
        admitted_at=work.admitted_at,
    )
