"""Регистрация своего согласованного документа в СЭД с аудитом обращений."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User
from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import DOC_UPDATED
from app.integrations.sed import SedProvider
from app.models.journal import AuditRecord
from app.models.teacher_docs import DocAttachment, DocItem, DocSedRegistration
from app.schemas.doc_sed import DocSedAttachment, DocSedDocument, DocSedResult
from app.services.teacher_docs import TeacherDocsService


class DocSedService:
    """Защищённые операции СЭД с общей транзакцией документа и локального провайдера."""

    def __init__(self, session: AsyncSession, docs: TeacherDocsService, provider: SedProvider) -> None:
        """Принять общие зависимости и выбранный конфигурацией провайдер."""
        self.session, self.docs, self.provider = session, docs, provider

    async def _document(self, doc: DocItem) -> DocSedDocument:
        attachments = list(
            await self.session.scalars(
                select(DocAttachment).where(DocAttachment.doc_id == doc.id).order_by(DocAttachment.id)
            )
        )
        if any(not item.ready for item in attachments):
            raise ApiError(409, "doc_attachment_not_ready", "Есть неподтверждённое вложение")
        return DocSedDocument(
            doc_id=doc.id,
            owner_teacher_id=doc.owner_teacher_id,
            type=doc.type,
            title=doc.title,
            attachments=[
                DocSedAttachment(
                    id=item.id, filename=item.filename, media_type=item.media_type, size_bytes=item.size_bytes
                )
                for item in attachments
            ],
        )

    def _audit(
        self,
        doc_id: UUID,
        actor: UUID,
        operation: str,
        result: DocSedResult | None,
        failure: ApiError | None,
    ) -> None:
        self.session.add(
            AuditRecord(
                entity="teacher_doc",
                entity_id=doc_id,
                actor_id=actor,
                action=f"sed_{operation}",
                created_at=datetime.now(UTC),
                before=None,
                after={"provider": self.provider.name, "outcome": "error" if failure else "success"}
                | ({"code": failure.code} if failure else {})
                | ({"external_id": result.external_id, "sed_status": result.status} if result else {}),
            )
        )

    async def _perform(self, user: User, doc_id: UUID, *, register: bool) -> DocSedResult:
        actor = await self.docs._actor(user, "sed_register" if register else "read")
        failure, result = None, None
        async with self.session.begin():
            doc = await self.docs._own(actor, doc_id, lock=True)
            if register and doc.status != "approved":
                raise ApiError(409, "doc_not_approved", "В СЭД регистрируется только согласованный документ")
            document = await self._document(doc) if register else None
            existing = await self.session.get(DocSedRegistration, (doc.id, self.provider.name))
            try:
                # Ошибка провайдера откатывает его изменения, но сохраняет аудит обращения.
                async with self.session.begin_nested():
                    result = (
                        await self.provider.register(document)
                        if document is not None
                        else await self.provider.status(doc.id)
                    )
                    if result.doc_id != doc.id or result.provider != self.provider.name:
                        raise ApiError(503, "sed_invalid_response", "СЭД вернула несогласованный ответ")
            except ApiError as exc:
                failure, result = exc, None
            self._audit(doc.id, actor, "register" if register else "status", result, failure)
            if register and result is not None and existing is None:
                await publish(
                    self.session,
                    DOC_UPDATED,
                    str(doc.id),
                    {
                        "doc_id": str(doc.id),
                        "owner_teacher_id": str(actor),
                        "status": doc.status,
                        "action": "sed_registered",
                        "sed_provider": result.provider,
                        "external_id": result.external_id,
                        "sed_status": result.status,
                    },
                )
            await self.session.flush()
        if failure is not None:
            raise failure
        if result is None:
            raise ApiError(503, "sed_invalid_response", "СЭД не вернула результат")
        return result

    async def register(self, user: User, doc_id: UUID) -> DocSedResult:
        """Зарегистрировать собственный approved и сохранить аудит повторных обращений."""
        return await self._perform(user, doc_id, register=True)

    async def status(self, user: User, doc_id: UUID) -> DocSedResult:
        """Прочитать состояние СЭД владельцу и зафиксировать обращение в аудите."""
        return await self._perform(user, doc_id, register=False)
