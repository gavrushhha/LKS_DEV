"""Транзакционные операции с очередью отчётов."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.report_job import ReportJob
from app.schemas.reports import ReportExportRequest
from app.services.report_jobs import report_request_hash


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
            query = select(ReportJob).where(ReportJob.id == job_id).with_for_update()
            job = await self._session.scalar(query)
            if job is None or job.status != "running" or job.claim_token != claim_token:
                raise ValueError("Задание не находится в обработке")
            job.file_key, job.expires_at, job.status, job.error_code = file_key, expires_at, "done", None

    async def fail(self, job_id: UUID, *, claim_token: UUID, error_code: str) -> None:
        """Сохранить код ошибки занятого задания."""
        async with self._session.begin():
            query = select(ReportJob).where(ReportJob.id == job_id).with_for_update()
            job = await self._session.scalar(query)
            if job is None or job.status != "running" or job.claim_token != claim_token:
                raise ValueError("Задание не находится в обработке")
            job.status, job.error_code = "failed", error_code
