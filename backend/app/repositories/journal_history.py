"""SQL-выборка истории дисциплины с поддержкой старых и полных снимков."""

from datetime import UTC, datetime, time
from uuid import UUID

from sqlalchemy import String, and_, cast, func, literal, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal import Attendance, AuditRecord, Grade, Lesson
from app.schemas.journal_history import HistoryFilters


class JournalHistoryRepository:
    """Чтение ограниченной страницы аудита в рамках дисциплины."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию общего пула приложения."""
        self._session = session

    async def page(
        self,
        offering_id: UUID,
        filters: HistoryFilters,
        *,
        current_group: str,
        allowed_groups: frozenset[str] | None,
        position: tuple[datetime, UUID] | None,
    ) -> list[AuditRecord]:
        """Применить все фильтры и область группы до сортировки и ограничения строк."""
        offering = func.coalesce(
            AuditRecord.after["offering_id"].as_string(),
            AuditRecord.before["offering_id"].as_string(),
            cast(Grade.offering_id, String),
            cast(Lesson.offering_id, String),
        )
        student = func.coalesce(
            AuditRecord.after["student_id"].as_string(),
            AuditRecord.before["student_id"].as_string(),
            cast(Grade.student_id, String),
            cast(Attendance.student_id, String),
        )
        query = (
            select(AuditRecord)
            .outerjoin(Grade, and_(AuditRecord.entity == "grade", Grade.id == AuditRecord.entity_id))
            .outerjoin(
                Attendance, and_(AuditRecord.entity == "attendance", Attendance.id == AuditRecord.entity_id)
            )
            .outerjoin(
                Lesson,
                or_(
                    and_(AuditRecord.entity == "lesson", Lesson.id == AuditRecord.entity_id),
                    and_(AuditRecord.entity == "attendance", Lesson.id == Attendance.lesson_id),
                ),
            )
            .where(
                AuditRecord.entity.in_(("lesson", "grade", "attendance")),
                func.lower(func.replace(offering, "-", "")) == offering_id.hex,
            )
        )
        if allowed_groups is not None:
            group = func.coalesce(
                AuditRecord.after["group_id"].as_string(),
                AuditRecord.before["group_id"].as_string(),
                literal(current_group),
            )
            query = query.where(group.in_(allowed_groups))
        if filters.entity is not None:
            query = query.where(AuditRecord.entity == filters.entity)
        if filters.action is not None:
            aliases = {
                "create": ("create", "created"),
                "update": ("update", "updated"),
                "delete": ("delete", "deleted"),
            }
            query = query.where(AuditRecord.action.in_(aliases[filters.action]))
        if filters.actor_id is not None:
            query = query.where(AuditRecord.actor_id == filters.actor_id)
        if filters.student_id is not None:
            query = query.where(func.lower(func.replace(student, "-", "")) == filters.student_id.hex)
        if filters.date_from is not None:
            query = query.where(AuditRecord.created_at >= datetime.combine(filters.date_from, time.min, UTC))
        if filters.date_to is not None:
            # Верхняя граница включает весь последний день, в том числе микросекунды.
            end = datetime.combine(filters.date_to, time.max, UTC)
            query = query.where(AuditRecord.created_at <= end)
        if position is not None:
            query = query.where(tuple_(AuditRecord.created_at, AuditRecord.id) < tuple_(*position))
        query = query.order_by(AuditRecord.created_at.desc(), AuditRecord.id.desc()).limit(filters.limit + 1)
        return list(await self._session.scalars(query))
