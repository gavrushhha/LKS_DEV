"""Подтверждение локальных фактов посещаемости в авторизованном журнале."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.attendance_rules import require_attendance_edit_window
from app.core.config import settings
from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.models.grading_rules import GradingAttendanceBasis
from app.models.journal import AuditRecord, JournalStudent, Lesson
from app.repositories.journal_repository import JournalRepository
from app.schemas.attendance_basis import AttendanceBasisRequest, AttendanceBasisResponse
from app.services.journal_access import JournalAccess


class AttendanceBasisService:
    """Серверное подтверждение без притворного происхождения из Тандема."""

    def __init__(self, session: AsyncSession, access: JournalAccess) -> None:
        """Принять общий пул и обязательную ресурсную авторизацию."""
        self._session = session
        self._access = access

    async def confirm(
        self, user: User, offering_id: UUID, data: AttendanceBasisRequest
    ) -> list[AttendanceBasisResponse]:
        """Проверить область, состояние и все строки до сохранения подтверждённых фактов."""
        if not set(user.roles) & {"teacher", "methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет права подтверждения фактов журнала")
        actor = grade_actor_id(user)
        if not data.reason.strip():
            raise ApiError(400, "validation_error", "Нужно непустое основание подтверждения")
        keys = {(item.student_id, item.lesson_id) for item in data.items}
        if len(keys) != len(data.items):
            raise ApiError(400, "validation_error", "Повторная строка основания")
        async with self._session.begin():
            resource = await self._access.require(user, offering_id, "write")
            await JournalRepository(self._session).require_open_offering(offering_id)
            students = set(
                (
                    await self._session.scalars(
                        select(JournalStudent.id).where(
                            JournalStudent.group_id == resource.group_id,
                            JournalStudent.id.in_({item.student_id for item in data.items}),
                        )
                    )
                ).all()
            )
            lessons = {
                row.id: row
                for row in (
                    await self._session.scalars(
                        select(Lesson).where(
                            Lesson.offering_id == offering_id,
                            Lesson.id.in_({item.lesson_id for item in data.items}),
                        )
                    )
                ).all()
            }
            now = datetime.now(UTC)
            journal_today = (now + timedelta(minutes=settings.journal_utc_offset_minutes)).date()
            for item in data.items:
                if item.student_id not in students or item.lesson_id not in lessons:
                    raise ApiError(
                        403, "insufficient_scope", "Строка не относится к зачисленному контингенту и занятию"
                    )
                require_attendance_edit_window(lessons[item.lesson_id].date, now, user.roles, data.reason)
                if item.completed is True and (
                    item.completed_at is None
                    or item.completed_at > now
                    or lessons[item.lesson_id].date > journal_today
                    or item.cancelled is True
                ):
                    raise ApiError(
                        400, "validation_error", "Завершение занятия не подтверждено согласованными фактами"
                    )
                if item.completed is not True and item.completed_at is not None:
                    raise ApiError(
                        400, "validation_error", "Время завершения допустимо только для завершённого занятия"
                    )
            responses = []
            for item in data.items:
                payload = item.model_dump(mode="json")
                revision = sha256(
                    json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                key = (offering_id, item.student_id, item.lesson_id)
                row = await self._session.get(GradingAttendanceBasis, key)
                if row is None or row.revision != revision:
                    before = None if row is None else {"revision": row.revision}
                    row = GradingAttendanceBasis(
                        offering_id=offering_id,
                        **item.model_dump(),
                        source_journal_guid=None,
                        source_event_guid=None,
                        revision=revision,
                        observed_at=now,
                        provenance="local_confirmation",
                        confirmed_by=actor,
                    )
                    await self._session.merge(row)
                    self._session.add(
                        AuditRecord(
                            id=uuid4(),
                            entity="attendance_basis",
                            entity_id=item.lesson_id,
                            action="confirmed",
                            actor_id=actor,
                            before=before,
                            after=payload
                            | {
                                "group_id": resource.group_id,
                                "revision": revision,
                                "provenance": "local_confirmation",
                                "reason": data.reason.strip(),
                            },
                            created_at=now,
                        )
                    )
                responses.append(
                    AttendanceBasisResponse(
                        **item.model_dump(),
                        revision=row.revision,
                        provenance=row.provenance,
                        confirmed_by=row.confirmed_by,
                        observed_at=row.observed_at,
                    )
                )
            await self._session.flush()
            return responses
