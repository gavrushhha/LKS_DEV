"""Транзакционные операции с очередью отчётов."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Update, and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.report_job import ReportJob
from app.schemas.reports import ReportExportRequest
from app.services.report_jobs import report_request_hash


def _update_attempt(job_id: UUID, claim_token: UUID) -> Update:
    return (
        update(ReportJob)
        .where(ReportJob.id == job_id, ReportJob.status == "running", ReportJob.claim_token == claim_token)
        .returning(ReportJob.id)
    )


class ReportJobRepository:
    """Очередь заданий с атомарным получением и дедупликацией."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию базы ЛКС."""
        self._session = session

    async def enqueue(self, owner_id: UUID, request: ReportExportRequest) -> ReportJob:
        """Создать либо вернуть активное идентичное задание владельца."""
        digest = report_request_hash(request)
        async with self._session.begin():
            # Блокировка удерживается до завершения транзакции, включая создание записи.
            await self._session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"report:{owner_id}:{digest}"},
            )
            existing = await self._session.scalar(
                select(ReportJob).where(
                    ReportJob.owner_id == owner_id,
                    ReportJob.request_hash == digest,
                    ReportJob.status.in_(("queued", "running")),
                )
            )
            if existing is not None:
                return existing
            job = ReportJob(
                id=uuid4(),
                owner_id=owner_id,
                request_hash=digest,
                request=request.model_dump(mode="json", by_alias=True, exclude_none=True),
                status="queued",
            )
            self._session.add(job)
            await self._session.flush()
            return job

    async def claim(self) -> ReportJob | None:
        """Атомарно занять старейшее задание без блокировки других обработчиков."""
        async with self._session.begin():
            job = await self._session.scalar(
                select(ReportJob)
                .where(
                    or_(
                        ReportJob.status == "queued",
                        and_(
                            ReportJob.status == "running",
                            ReportJob.claimed_at < datetime.now(UTC) - timedelta(minutes=30),
                        ),
                    )
                )
                .order_by(ReportJob.created_at, ReportJob.id)
                .limit(1)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            if job is not None:
                job.status = "running"
                job.claim_token = uuid4()
                job.claimed_at = datetime.now(UTC)
                await self._session.flush()
            return job

    async def finish(self, job_id: UUID, *, claim_token: UUID, file_key: str, expires_at: datetime) -> None:
        """Зафиксировать сохранённый результат занятого задания."""
        async with self._session.begin():
            changed_id = await self._session.scalar(
                _update_attempt(job_id, claim_token).values(
                    file_key=file_key, expires_at=expires_at, status="done", error_code=None
                )
            )
            if changed_id is None:
                raise ValueError("Задание не находится в обработке")

    async def fail(self, job_id: UUID, *, claim_token: UUID, error_code: str) -> None:
        """Сохранить код ошибки занятого задания."""
        async with self._session.begin():
            changed_id = await self._session.scalar(
                _update_attempt(job_id, claim_token).values(status="failed", error_code=error_code)
            )
            if changed_id is None:
                raise ValueError("Задание не находится в обработке")
