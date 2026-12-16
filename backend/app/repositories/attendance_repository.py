"""Транзакционная запись посещаемости в БД ЛКС."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.events.outbox import publish
from app.events.types import ATTENDANCE_MARKED
from app.integrations.access import AccessClient
from app.models.journal import Attendance, AuditRecord, JournalStudent, Lesson, Offering
from app.repositories.bulk_idempotency import reserve_bulk_request
from app.repositories.journal_audit import snapshot_attendance
from app.repositories.statement_state import read_statement_status, require_writable_statement
from app.schemas.attendance import AttendanceBulkItem
from app.schemas.journal import BulkError, BulkResult


class AttendanceRepository:
    """Массовое создание и обновление отметок одного занятия."""

    def __init__(self, session: AsyncSession, access: AccessClient | None = None) -> None:
        """Использовать сессию общего пула ЛКС."""
        self._session = session
        self._access = access

    async def bulk_upsert(
        self,
        offering_id: UUID,
        lesson_id: UUID,
        actor_id: UUID,
        roles: tuple[str, ...],
        key: UUID,
        fingerprint: str,
        items: list[tuple[int, AttendanceBulkItem]],
        errors: list[BulkError],
        reason: str | None = None,
    ) -> BulkResult:
        """Применить допустимые отметки и аудит атомарно вместе с результатом запроса."""
        async with self._session.begin():
            # Общий порядок блокировок журнала: дисциплина, затем занятие.
            offering = await self._session.scalar(
                select(Offering)
                .where(Offering.id == offering_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if offering is None:
                raise ApiError(404, "offering_not_found", "Дисциплина не найдена")
            if not set(roles) & {"methodist", "admin"} and not (
                "teacher" in roles and actor_id == offering.teacher_id
            ):
                raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")
            lesson = await self._session.scalar(
                select(Lesson)
                .where(Lesson.id == lesson_id, Lesson.offering_id == offering_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if lesson is None:
                raise ApiError(404, "lesson_not_found", "Занятие дисциплины не найдено")
            if self._access is not None:
                # Проверка использует группу обновлённой и заблокированной дисциплины.
                for kind, identifier in (("offering", str(offering.id)), ("group", offering.group_id)):
                    if not await self._access.has_access(str(actor_id), kind, identifier, "write"):
                        raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине или группе")
            now = datetime.now(UTC)
            status = await read_statement_status(self._session, offering_id)
            require_writable_statement(status)
            reason = (reason or "").strip() or None
            record, reserved = await reserve_bulk_request(
                self._session, key, actor_id, offering_id, "attendance:bulk", fingerprint, now
            )
            if not reserved:
                return BulkResult.model_validate(record.result)
            result = BulkResult(errors=errors.copy())
            enrolled = set(
                await self._session.scalars(
                    select(JournalStudent.id)
                    .where(
                        JournalStudent.group_id == offering.group_id,
                        JournalStudent.id.in_([item.student_id for _, item in items]),
                    )
                    .with_for_update(read=True)
                )
            )
            existing = {
                a.student_id: a
                for a in await self._session.scalars(
                    select(Attendance)
                    .where(
                        Attendance.lesson_id == lesson_id,
                        Attendance.student_id.in_(enrolled),
                        Attendance.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
            }
            for index, item in items:
                if item.student_id not in enrolled:
                    result.errors.append(
                        BulkError(
                            index=index, code="student_not_enrolled", message="Студент не зачислен в группу"
                        )
                    )
                    continue
                mark = existing.get(item.student_id)
                if mark is not None and mark.status == item.status:
                    result.skipped += 1
                    continue
                before = (
                    snapshot_attendance(mark, offering_id=str(offering_id), group_id=offering.group_id)
                    if mark is not None
                    else None
                )
                created = mark is None
                if mark is None:
                    mark = Attendance(
                        id=uuid4(), lesson_id=lesson_id, student_id=item.student_id, status=item.status
                    )
                    self._session.add(mark)
                    existing[item.student_id] = mark
                else:
                    mark.status = item.status
                self._session.add(
                    AuditRecord(
                        id=uuid4(),
                        entity="attendance",
                        entity_id=mark.id,
                        action="created" if created else "updated",
                        actor_id=actor_id,
                        before=before,
                        after=snapshot_attendance(
                            mark, offering_id=str(offering_id), group_id=offering.group_id
                        )
                        | ({"reason": reason} if reason is not None else {}),
                        # Порядок применённых строк пакета должен сохраняться в истории.
                        created_at=now + timedelta(microseconds=result.applied),
                    )
                )
                await publish(
                    self._session,
                    ATTENDANCE_MARKED,
                    str(mark.id),
                    {
                        "lesson_id": str(lesson_id),
                        "student_id": str(item.student_id),
                        "status": item.status,
                    },
                )
                result.applied += 1
                result.created += int(created)
                result.updated += int(not created)
            result.errors.sort(key=lambda error: error.index)
            record.result = result.model_dump(mode="json")
            await self._session.flush()
            return result
