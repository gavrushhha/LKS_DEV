"""Создание, отправка и чтение личных справок о болезни."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import SICK_LEAVE_SUBMITTED
from app.integrations.access import AccessClient
from app.integrations.sick_leave_files import SickLeaveFiles
from app.models.journal import AuditRecord
from app.models.sick_leave import SickLeave, SickLeaveUpload
from app.schemas.sick_leave import (
    SickLeaveCreate,
    SickLeaveCreated,
    SickLeaveList,
    SickLeaveResult,
    SickLeaveSubmit,
)


class SickLeaveService:
    """Личные операции студента с транзакционной отправкой справки."""

    def __init__(self, session: AsyncSession, access: AccessClient, files: SickLeaveFiles) -> None:
        """Принять сессию и заменяемые клиенты прав и файлов."""
        self.session = session
        self.access = access
        self.files = files

    async def _actor(self, user: User, action: str) -> UUID:
        if "student" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Доступно только студенту")
        actor = grade_actor_id(user)
        if not await self.access.has_access(user.id, "student", str(actor), f"sick_leave_{action}"):
            raise ApiError(403, "insufficient_scope", "Недостаточно прав")
        return actor

    @staticmethod
    def _consent(consent: bool) -> None:
        if not consent:
            raise ApiError(403, "consent_required", "Необходимо согласие на обработку справки")

    @staticmethod
    def _size(size: int) -> None:
        if size > settings.sick_leave_max_file_bytes:
            raise ApiError(413, "sick_leave_file_too_large", "Файл справки превышает допустимый размер")

    def _audit(self, doc: SickLeave, actor: UUID, action: str, before: dict[str, object] | None) -> None:
        self.session.add(
            AuditRecord(
                entity="sick_leave",
                entity_id=doc.id,
                actor_id=actor,
                action=action,
                before=before,
                after={"status": doc.status},
                created_at=datetime.now(UTC),
            )
        )

    async def create(self, user: User, data: SickLeaveCreate) -> SickLeaveCreated:
        """Создать свой черновик с серверным согласием и ограниченной формой загрузки."""
        actor = await self._actor(user, "create")
        self._consent(data.consent)
        self._size(data.size_bytes)
        file_id = uuid4()
        form = await self.files.upload_form(file_id, data.media_type, data.size_bytes)
        async with self.session.begin():
            doc = SickLeave(
                id=uuid4(),
                student_id=actor,
                from_date=data.from_date,
                to_date=data.to_date,
                file_id=file_id,
                status="draft",
                consent_at=datetime.now(UTC),
                note=data.note,
            )
            self.session.add(doc)
            await self.session.flush()
            self.session.add(
                SickLeaveUpload(
                    file_id=file_id,
                    sick_leave_id=doc.id,
                    media_type=data.media_type,
                    size_bytes=data.size_bytes,
                )
            )
            self._audit(doc, actor, "created", None)
            result = SickLeaveCreated(sick_leave=SickLeaveResult.model_validate(doc), upload=form)
        return result

    async def _own(self, actor: UUID, doc_id: UUID, *, lock: bool = False) -> SickLeave:
        query = select(SickLeave).where(SickLeave.id == doc_id)
        if lock:
            query = query.with_for_update()
        doc = await self.session.scalar(query)
        if doc is None:
            raise ApiError(404, "sick_leave_not_found", "Справка не найдена")
        if doc.student_id != actor:
            raise ApiError(403, "insufficient_scope", "Доступна только собственная справка")
        return doc

    async def submit(self, user: User, doc_id: UUID, data: SickLeaveSubmit | None) -> SickLeaveResult:
        """Проверить файл и атомарно отправить справку вместе с событием и аудитом."""
        actor = await self._actor(user, "submit")
        self._consent(data is not None and data.consent)
        async with self.session.begin():
            doc = await self._own(actor, doc_id, lock=True)
            if doc.status == "submitted":
                return SickLeaveResult.model_validate(doc)
            upload = await self.session.scalar(
                select(SickLeaveUpload).where(
                    SickLeaveUpload.sick_leave_id == doc.id,
                    SickLeaveUpload.file_id == doc.file_id,
                )
            )
            if upload is None:
                raise ApiError(409, "sick_leave_upload_missing", "Создайте справку с новой загрузкой файла")
            self._size(upload.size_bytes)
            await self.files.seal(upload.file_id, upload.media_type, upload.size_bytes)
            doc.status = "submitted"
            # Время первоначального явного согласия не подменяется датой повторного запроса.
            doc.consent_at = doc.consent_at or datetime.now(UTC)
            self._audit(doc, actor, "submitted", {"status": "draft"})
            await publish(
                self.session,
                SICK_LEAVE_SUBMITTED,
                str(doc.id),
                {
                    "sick_leave_id": str(doc.id),
                    "student_id": str(actor),
                    "from": doc.from_date.isoformat(),
                    "to": doc.to_date.isoformat(),
                },
            )
            await self.session.flush()
            result = SickLeaveResult.model_validate(doc)
        return result

    async def get(self, user: User, doc_id: UUID) -> SickLeaveResult:
        """Получить свою справку без доступа к объектам хранилища."""
        actor = await self._actor(user, "read")
        return SickLeaveResult.model_validate(await self._own(actor, doc_id))

    async def list(self, user: User, limit: int, cursor: UUID | None) -> SickLeaveList:
        """Прочитать страницу справок только текущего студента."""
        actor = await self._actor(user, "read")
        query = select(SickLeave).where(SickLeave.student_id == actor)
        if cursor is not None:
            query = query.where(SickLeave.id > cursor)
        rows = list(await self.session.scalars(query.order_by(SickLeave.id).limit(limit + 1)))
        return SickLeaveList(
            items=[SickLeaveResult.model_validate(row) for row in rows[:limit]],
            next_cursor=rows[limit - 1].id if len(rows) > limit else None,
        )
