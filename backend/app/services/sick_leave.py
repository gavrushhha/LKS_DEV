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
from app.models.journal import Attendance, AuditRecord, JournalStudent, Lesson
from app.models.sick_leave import SickLeave, SickLeaveLesson, SickLeaveNotificationBatch, SickLeaveUpload
from app.schemas.sick_leave import (
    SickLeaveAbsence,
    SickLeaveAbsenceList,
    SickLeaveCreate,
    SickLeaveCreated,
    SickLeaveList,
    SickLeaveResult,
    SickLeaveSubmit,
)
from app.services.sick_leave_download import read_sick_leave_file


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
        if not await self.access.has_access(
            user.id, "student", str(actor), f"sick_leave_{action}", fresh=True
        ):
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

    def _audit(
        self,
        doc: SickLeave,
        actor: UUID,
        action: str,
        before: dict[str, object] | None,
        lesson_ids: list[UUID] | None = None,
    ) -> None:
        self.session.add(
            AuditRecord(
                entity="sick_leave",
                entity_id=doc.id,
                actor_id=actor,
                action=action,
                before=before,
                after={"status": doc.status}
                | (
                    {"lesson_ids": [str(lesson_id) for lesson_id in lesson_ids]}
                    if lesson_ids is not None
                    else {}
                ),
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
                if data is not None and data.lesson_ids is not None:
                    linked = set(
                        await self.session.scalars(
                            select(SickLeaveLesson.lesson_id).where(
                                SickLeaveLesson.sick_leave_id == doc.id,
                            )
                        )
                    )
                    if set(data.lesson_ids) != linked:
                        raise ApiError(
                            409, "sick_leave_already_submitted", "Нельзя менять выбор отправленной справки"
                        )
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
            lesson_ids = await self._link_absences(doc, data.lesson_ids if data is not None else None)
            await self.files.seal(upload.file_id, upload.media_type, upload.size_bytes)
            doc.status = "submitted"
            # Время первоначального явного согласия не подменяется датой повторного запроса.
            doc.consent_at = doc.consent_at or datetime.now(UTC)
            self._audit(doc, actor, "submitted", {"status": "draft"}, lesson_ids)
            group_id = await self.session.scalar(
                select(JournalStudent.group_id).where(
                    JournalStudent.id == actor,
                )
            )
            self.session.add(
                SickLeaveNotificationBatch(
                    sick_leave_id=doc.id,
                    group_id=group_id,
                    queued_at=datetime.now(UTC),
                )
            )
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

    async def _link_absences(self, doc: SickLeave, selected: list[UUID] | None) -> list[UUID]:
        query = (
            select(Attendance.lesson_id)
            .join(Lesson, Lesson.id == Attendance.lesson_id)
            .where(
                Attendance.student_id == doc.student_id,
                Attendance.deleted_at.is_(None),
                Attendance.status.in_(["absent", "excused", "sick"]),
                Lesson.date.between(doc.from_date, doc.to_date),
            )
        )
        if selected is not None:
            query = query.where(Lesson.id.in_(set(selected)))
        # Журнал блокирует занятие до отметок. Сначала защищаем занятия от изменений
        # в порядке UUID, затем повторно проверяем пропуски после возможного ожидания.
        lessons = list(
            await self.session.scalars(query.order_by(Lesson.id).with_for_update(of=Lesson, read=True))
        )
        found = set(
            await self.session.scalars(
                query.where(Lesson.id.in_(lessons)).order_by(Attendance.id).with_for_update(of=Attendance)
            )
        )
        if selected is not None and set(selected) != found:
            raise ApiError(
                400, "invalid_sick_leave_lessons", "Выберите собственные пропуски в периоде справки"
            )
        self.session.add_all(
            [SickLeaveLesson(sick_leave_id=doc.id, lesson_id=lesson_id) for lesson_id in sorted(found)]
        )
        return sorted(found)

    async def absences(
        self,
        user: User,
        doc_id: UUID,
        limit: int,
        cursor: UUID | None,
    ) -> SickLeaveAbsenceList:
        """Предложить только свои активные пропуски внутри включительного периода справки."""
        actor = await self._actor(user, "read")
        doc = await self._own(actor, doc_id)
        query = (
            select(Attendance, Lesson, SickLeaveLesson.lesson_id)
            .select_from(Attendance)
            .join(
                Lesson,
                Lesson.id == Attendance.lesson_id,
            )
            .outerjoin(
                SickLeaveLesson,
                ((SickLeaveLesson.lesson_id == Lesson.id) & (SickLeaveLesson.sick_leave_id == doc.id)),
            )
            .where(
                Attendance.student_id == actor,
                Attendance.deleted_at.is_(None),
                Attendance.status.in_(["absent", "excused", "sick"]),
                Lesson.date.between(doc.from_date, doc.to_date),
            )
        )
        if cursor is not None:
            query = query.where(Lesson.id > cursor)
        rows = (await self.session.execute(query.order_by(Lesson.id).limit(limit + 1))).all()
        return SickLeaveAbsenceList(
            items=[
                SickLeaveAbsence(
                    attendance_id=mark.id,
                    lesson_id=lesson.id,
                    offering_id=lesson.offering_id,
                    date=lesson.date,
                    pair_number=lesson.pair_number,
                    status=mark.status,
                    respectful=mark.absence_valid,
                    linked=linked is not None,
                )
                for mark, lesson, linked in rows[:limit]
            ],
            next_cursor=rows[limit - 1][1].id if len(rows) > limit else None,
        )

    async def get(self, user: User, doc_id: UUID) -> SickLeaveResult:
        """Получить свою справку без доступа к объектам хранилища."""
        actor = await self._actor(user, "read")
        return SickLeaveResult.model_validate(await self._own(actor, doc_id))

    async def download(self, user: User, doc_id: UUID) -> tuple[bytes, str]:
        """Проверить личную область и отдельное право скачивания перед чтением файла."""
        actor = await self._actor(user, "read")
        await self._actor(user, "download")
        async with self.session.begin():
            doc = await self._own(actor, doc_id)
            result = await read_sick_leave_file(self.session, self.files, doc, actor)
        return result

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
