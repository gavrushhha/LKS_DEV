"""Общие правила для фоновых заданий отчётов."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.report_types import ReportFormat
from app.models.report_job import ReportJob
from app.schemas.reports import ReportExportRequest
from app.services.report_data import ReportDataService
from app.services.report_export import render_report


def report_request_hash(request: ReportExportRequest) -> str:
    """Получить стабильный хеш нормализованных параметров и формата."""
    value = request.model_dump(mode="json", by_alias=True, exclude_none=True)
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class JobQueue(Protocol):
    """Транзакционные переходы состояния задания."""

    async def claim(self) -> ReportJob | None:
        """Занять одно задание."""
        ...

    async def finish(self, job_id: UUID, *, claim_token: UUID, file_key: str, expires_at: datetime) -> None:
        """Сохранить результат задания."""
        ...

    async def fail(self, job_id: UUID, *, claim_token: UUID, error_code: str) -> None:
        """Сохранить код ошибки задания."""
        ...


class JobIdentity(Protocol):
    """Получение актуальной доверенной личности владельца."""

    async def resolve(self, owner_id: UUID) -> User:
        """Получить пользователя с подтверждёнными ролями и связями."""
        ...


class JobFiles(Protocol):
    """Закрытое хранилище сформированных файлов."""

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        """Сохранить файл без публичного доступа."""
        ...


class ReportJobWorker:
    """Обработка задания с повторной авторизацией владельца."""

    def __init__(
        self, queue: JobQueue, identity: JobIdentity, data: ReportDataService, files: JobFiles
    ) -> None:
        """Принять проверяемые зависимости обработчика."""
        self._queue, self._identity, self._data, self._files = queue, identity, data, files

    async def run_once(self) -> bool:
        """Выполнить одно задание или сообщить о пустой очереди."""
        job = await self._queue.claim()
        if job is None:
            return False
        if job.claim_token is None:
            raise RuntimeError("Задание не имеет токена обработки")
        try:
            request = ReportExportRequest.model_validate(job.request)
            user = await self._identity.resolve(job.owner_id)
            if user.id != str(job.owner_id):
                raise ApiError(503, "report_identity_mismatch", "Личность владельца не подтверждена")
            rows = await self._data.build(user, request.type, request.params)
            content = await run_in_threadpool(render_report, request.type, request.format, rows)
            key = f"reports/{job.owner_id}/{job.id}/{job.claim_token}.{request.format.value}"
            media = (
                "application/pdf"
                if request.format == ReportFormat.PDF
                else ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            )
            await self._files.put(key, content, media)
            await self._queue.finish(
                job.id,
                claim_token=job.claim_token,
                file_key=key,
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        except ApiError as exc:
            await self._queue.fail(job.id, claim_token=job.claim_token, error_code=exc.code)
        except Exception:
            await self._queue.fail(job.id, claim_token=job.claim_token, error_code="report_generation_failed")
        return True
