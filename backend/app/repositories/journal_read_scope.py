"""SQL-ограничения личного и группового чтения учебных данных."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import ColumnElement, and_, false, or_, select, true, tuple_

from app.models.journal import JournalStudent, Offering
from app.repositories.teaching import teaches


@dataclass(frozen=True)
class JournalReadScope:
    """Серверная область с независимыми полными и личными разрешениями."""

    unrestricted: bool = False
    teacher_id: UUID | None = None
    group_ids: frozenset[str] = frozenset()
    student_ids: frozenset[UUID] = frozenset()
    offering_ids: frozenset[UUID] | None = None
    offering_groups: frozenset[tuple[UUID, str]] | None = None

    def full_offering_predicate(self) -> ColumnElement[bool]:
        """Ограничить дисциплины, в которых разрешены все строки и агрегаты."""
        if self.unrestricted:
            return true()
        teacher = teaches(self.teacher_id) if self.teacher_id is not None else false()
        return or_(teacher, Offering.group_id.in_(self.group_ids))

    def offering_predicate(self) -> ColumnElement[bool]:
        """Пересечь учебную связь с подтверждёнными ресурсными разрешениями."""
        personal_groups = select(JournalStudent.group_id).where(JournalStudent.id.in_(self.student_ids))
        predicate = or_(self.full_offering_predicate(), Offering.group_id.in_(personal_groups))
        if self.offering_ids is not None:
            predicate = and_(predicate, Offering.id.in_(self.offering_ids))
        if self.offering_groups is not None:
            predicate = and_(predicate, tuple_(Offering.id, Offering.group_id).in_(self.offering_groups))
        return predicate

    def student_predicate(self) -> ColumnElement[bool]:
        """Ограничить строки до чтения оценок, агрегации и расчёта."""
        return or_(self.full_offering_predicate(), JournalStudent.id.in_(self.student_ids))
