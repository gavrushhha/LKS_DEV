"""Создание работ и выдача ссылок на версии файлов."""

import asyncio
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]
from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from app.core.access_deps import AccessClientDep
from app.core.config import settings
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.lks_db import LksSessionDep
from app.models.thesis import ThesisVersion, ThesisWork

_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, description in (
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
    """Созданная работа."""

    id: UUID
    status: str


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
