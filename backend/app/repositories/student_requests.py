"""Доступ к сохранённым студенческим заявкам."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.student_requests import RequestAttachment, RequestTemplate, StudentRequest


class StudentRequestRepository:
    """Операции с шаблонами и заявками в текущей транзакции."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def templates(self) -> list[RequestTemplate]:
        """Получить активные шаблоны для последующей проверки доступа."""
        rows = await self.session.scalars(
            select(RequestTemplate).where(RequestTemplate.is_active.is_(True)).order_by(RequestTemplate.code)
        )
        return list(rows)

    async def template(self, template_id: UUID) -> RequestTemplate | None:
        """Получить активную версию шаблона."""
        return await self.session.scalar(
            select(RequestTemplate).where(
                RequestTemplate.id == template_id, RequestTemplate.is_active.is_(True)
            )
        )

    async def request(self, request_id: UUID, *, lock: bool = False) -> StudentRequest | None:
        """Получить заявку, при записи блокируя её до конца транзакции."""
        query = select(StudentRequest).where(StudentRequest.id == request_id)
        if lock:
            query = query.with_for_update()
        return await self.session.scalar(query)

    async def own_requests(self, student_id: UUID) -> list[StudentRequest]:
        """Получить только заявки идентифицированного студента."""
        rows = await self.session.scalars(
            select(StudentRequest)
            .where(StudentRequest.student_id == student_id)
            .order_by(StudentRequest.created_at.desc(), StudentRequest.id)
        )
        return list(rows)

    async def scoped_requests(self, scope_id: str) -> list[StudentRequest]:
        """Получить заявки одной предварительно подтверждённой области."""
        rows = await self.session.scalars(
            select(StudentRequest)
            .where(StudentRequest.scope_id == scope_id, StudentRequest.status != "draft")
            .order_by(StudentRequest.created_at, StudentRequest.id)
        )
        return list(rows)

    async def attachment(self, request_id: UUID, attachment_id: UUID) -> RequestAttachment | None:
        """Получить метаданные файла только в составе выбранной заявки."""
        return await self.session.scalar(
            select(RequestAttachment).where(
                RequestAttachment.id == attachment_id, RequestAttachment.request_id == request_id
            )
        )

    async def attachments(self, request_id: UUID) -> list[RequestAttachment]:
        """Получить метаданные файлов одной заявки."""
        rows = await self.session.scalars(
            select(RequestAttachment).where(RequestAttachment.request_id == request_id)
        )
        return list(rows)
