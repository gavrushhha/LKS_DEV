"""Личные документы преподавателя и подтверждение загрузки вложений."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import DOC_CREATED, DOC_UPDATED
from app.integrations.access import AccessClient
from app.integrations.teacher_doc_files import TeacherDocFiles
from app.models.journal import AuditRecord
from app.models.teacher_docs import DocAttachment, DocItem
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


class TeacherDocsService:
    """Операции владельца с транзакционными изменениями документа и вложений."""

    def __init__(self, session: AsyncSession, access: AccessClient, files: TeacherDocFiles) -> None:
        """Принять общую сессию и заменяемые клиенты прав и хранилища."""
        self.session, self.access, self.files = session, access, files

    async def _actor(self, user: User, action: str) -> UUID:
        if "teacher" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Операция доступна преподавателю")
        actor = grade_actor_id(user)
        if not await self.access.has_access(user.id, "teacher", str(actor), f"doc_{action}", fresh=True):
            raise ApiError(403, "insufficient_scope", "Нет прав на документы преподавателя")
        return actor

    async def _own(self, actor: UUID, doc_id: UUID, *, write: bool = False, lock: bool = False) -> DocItem:
        query = select(DocItem).where(DocItem.id == doc_id, DocItem.owner_teacher_id == actor)
        if write or lock:
            query = query.with_for_update()
        doc = await self.session.scalar(query.execution_options(populate_existing=True))
        if doc is None:
            # Чужая строка проверяется без блокировки, даже если её сейчас изменяют.
            if await self.session.scalar(select(DocItem.id).where(DocItem.id == doc_id)) is not None:
                raise ApiError(403, "insufficient_scope", "Доступен только собственный документ")
            raise ApiError(404, "doc_not_found", "Документ не найден")
        if write and doc.status != "draft":
            raise ApiError(409, "doc_not_draft", "Изменять можно только черновик")
        return doc

    async def _results(self, docs: list[DocItem]) -> list[DocResult]:
        if not docs:
            return []
        attachments = list(
            await self.session.scalars(
                select(DocAttachment)
                .where(DocAttachment.doc_id.in_([doc.id for doc in docs]))
                .order_by(DocAttachment.id)
            )
        )
        grouped: dict[UUID, list[AttachmentResult]] = {}
        for item in attachments:
            grouped.setdefault(item.doc_id, []).append(AttachmentResult.model_validate(item))
        return [
            DocResult.model_validate(doc).model_copy(update={"attachments": grouped.get(doc.id, [])})
            for doc in docs
        ]

    def _audit(
        self,
        doc: DocItem,
        actor: UUID,
        action: str,
        file_id: UUID | None = None,
        *,
        task_id: UUID | None = None,
    ) -> None:
        self.session.add(
            AuditRecord(
                entity="teacher_doc",
                entity_id=doc.id,
                actor_id=actor,
                action=action,
                created_at=datetime.now(UTC),
                before=None,
                after={"status": doc.status}
                | ({"file_id": str(file_id)} if file_id else {})
                | ({"task_id": str(task_id)} if task_id else {}),
            )
        )

    async def _changed(
        self,
        doc: DocItem,
        actor: UUID,
        action: str,
        file_id: UUID | None = None,
        *,
        task_id: UUID | None = None,
    ) -> None:
        self._audit(doc, actor, action, file_id, task_id=task_id)
        await publish(
            self.session,
            DOC_CREATED if action == "created" else DOC_UPDATED,
            str(doc.id),
            {
                "doc_id": str(doc.id),
                "owner_teacher_id": str(doc.owner_teacher_id),
                "status": doc.status,
                "action": action,
            }
            | ({"task_id": str(task_id)} if task_id else {}),
        )
        await self.session.flush()

    async def create(self, user: User, data: DocCreate) -> DocResult:
        """Создать свой черновик с аудитом и событием в одной транзакции."""
        actor = await self._actor(user, "create")
        async with self.session.begin():
            doc = DocItem(id=uuid4(), owner_teacher_id=actor, status="draft", **data.model_dump())
            self.session.add(doc)
            await self._changed(doc, actor, "created")
            result = DocResult.model_validate(doc)
        return result

    async def get(self, user: User, doc_id: UUID) -> DocResult:
        """Прочитать свою карточку с метаданными вложений."""
        actor = await self._actor(user, "read")
        async with self.session.begin():
            result = (await self._results([await self._own(actor, doc_id, lock=True)]))[0]
        return result

    async def list(self, user: User, status: DocStatus | None, limit: int, cursor: UUID | None) -> DocList:
        """Ограничить список владельцем и статусом до пагинации."""
        actor = await self._actor(user, "read")
        query = select(DocItem).where(DocItem.owner_teacher_id == actor)
        if status is not None:
            query = query.where(DocItem.status == status)
        if cursor is not None:
            query = query.where(DocItem.id > cursor)
        rows = list(await self.session.scalars(query.order_by(DocItem.id).limit(limit + 1)))
        return DocList(
            items=await self._results(rows[:limit]),
            next_cursor=rows[limit - 1].id if len(rows) > limit else None,
        )

    async def archive(self, user: User, doc_id: UUID) -> DocArchiveResult:
        """Архивировать завершённый документ владельца с защитой повторных запросов."""
        actor = await self._actor(user, "archive")
        async with self.session.begin():
            doc = await self._own(actor, doc_id, lock=True)
            if doc.status != "archived":
                if doc.status not in {"approved", "rejected"}:
                    raise ApiError(409, "doc_not_finished", "Архивировать можно только завершённый документ")
                doc.status = "archived"
                await self._changed(doc, actor, "archived")
            result = DocArchiveResult(id=doc.id, status="archived")
        return result

    async def patch(self, user: User, doc_id: UUID, data: DocPatch) -> DocResult:
        """Изменить только явно указанные поля собственного черновика."""
        actor = await self._actor(user, "write")
        # Ответ PATCH содержит полную карточку, включая метаданные вложений.
        await self._actor(user, "read")
        async with self.session.begin():
            doc = await self._own(actor, doc_id, write=True)
            changes = data.model_dump(exclude_unset=True)
            if any(getattr(doc, key) != value for key, value in changes.items()):
                for key, value in changes.items():
                    setattr(doc, key, value)
                await self._changed(doc, actor, "updated")
            result = (await self._results([doc]))[0]
        return result

    async def add_attachment(self, user: User, doc_id: UUID, data: AttachmentCreate) -> AttachmentUpload:
        """Создать параметры вложения и форму загрузки собственного черновика."""
        actor = await self._actor(user, "write")
        async with self.session.begin():
            doc = await self._own(actor, doc_id, write=True)
            if data.size_bytes > settings.teacher_docs_max_file_bytes:
                raise ApiError(413, "doc_file_too_large", "Вложение превышает допустимый размер")
            item = DocAttachment(id=uuid4(), doc_id=doc.id, ready=False, **data.model_dump())
            form = await self.files.upload_form(item.id, item.media_type, item.size_bytes)
            self.session.add(item)
            await self._changed(doc, actor, "attachment_created", item.id)
            result = AttachmentUpload(attachment=AttachmentResult.model_validate(item), upload=form)
        return result

    async def _attachment(self, doc_id: UUID, file_id: UUID) -> DocAttachment:
        item = await self.session.get(DocAttachment, file_id)
        if item is None:
            raise ApiError(404, "doc_attachment_not_found", "Вложение не найдено")
        if item.doc_id != doc_id:
            raise ApiError(403, "insufficient_scope", "Вложение принадлежит другому документу")
        return item

    async def complete_attachment(self, user: User, doc_id: UUID, file_id: UUID) -> AttachmentResult:
        """Проверить фактическую загрузку и зафиксировать защищённую копию один раз."""
        actor = await self._actor(user, "write")
        async with self.session.begin():
            doc = await self._own(actor, doc_id, write=True)
            item = await self._attachment(doc.id, file_id)
            if not item.ready:
                await self.files.seal(item.id, item.media_type, item.size_bytes)
                item.ready = True
                await self._changed(doc, actor, "attachment_confirmed", item.id)
            result = AttachmentResult.model_validate(item)
        return result

    async def remove_attachment(self, user: User, doc_id: UUID, file_id: UUID) -> None:
        """Удалить связь вложения с собственным черновиком с аудитом и событием."""
        actor = await self._actor(user, "write")
        async with self.session.begin():
            doc = await self._own(actor, doc_id, write=True)
            item = await self._attachment(doc.id, file_id)
            await self.session.delete(item)
            await self._changed(doc, actor, "attachment_removed", file_id)

    async def download(self, user: User, doc_id: UUID, file_id: UUID) -> tuple[bytes, AttachmentResult]:
        """Выдать подтверждённые байты после проверки двух grants и фиксации аудита."""
        actor = await self._actor(user, "read")
        await self._actor(user, "download")
        async with self.session.begin():
            doc = await self._own(actor, doc_id, lock=True)
            item = await self._attachment(doc.id, file_id)
            if not item.ready:
                raise ApiError(409, "doc_attachment_not_ready", "Загрузка вложения не подтверждена")
            content = await self.files.download(item.id, item.media_type, item.size_bytes)
            self._audit(doc, actor, "downloaded", item.id)
            await self.session.flush()
            result = AttachmentResult.model_validate(item)
        return content, result
