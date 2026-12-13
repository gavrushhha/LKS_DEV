"""Чтение и запись локальных проекций зачётки."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, case, false, or_, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gradebook import GradebookEntry, RetakeHistory, TranscriptSnapshot
from app.models.journal import JournalStudent, Offering


@dataclass(frozen=True)
class GradebookReadScope:
    """Подтверждённая область чтения одного студента."""

    all_student_data: bool
    group_ids: frozenset[str]
    teacher_id: UUID | None


@dataclass(frozen=True)
class GradebookRead:
    """Доступные реквизиты и аттестации из одного снимка БД."""

    book_number: str | None
    has_snapshot: bool
    entries: list[GradebookEntry]


class GradebookRepository:
    """Репозиторий проекций с защитой от устаревших снимков и переадресации."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def read(
        self,
        student_id: UUID,
        scope: GradebookReadScope,
        *,
        semester: int | None = None,
        discipline_id: str | None = None,
    ) -> GradebookRead | None:
        """Прочитать только разрешённые аттестации и реквизиты студента."""
        full = true() if scope.all_student_data else JournalStudent.group_id.in_(scope.group_ids)
        teacher_entries = (
            GradebookEntry.offering_id.in_(select(Offering.id).where(Offering.teacher_id == scope.teacher_id))
            if scope.teacher_id is not None
            else false()
        )
        has_teacher_entry = (
            select(1).where(GradebookEntry.student_id == student_id, teacher_entries).correlate(None).exists()
        )
        conditions = [GradebookEntry.student_id == JournalStudent.id, or_(full, teacher_entries)]
        if semester is not None:
            conditions.append(GradebookEntry.semester == semester)
        if discipline_id is not None:
            conditions.append(GradebookEntry.discipline_id == discipline_id)
        query = (
            select(
                case((full, TranscriptSnapshot.book_number)),
                case((full, TranscriptSnapshot.id.is_not(None)), else_=False),
                GradebookEntry,
            )
            .select_from(JournalStudent)
            .outerjoin(TranscriptSnapshot, TranscriptSnapshot.student_id == JournalStudent.id)
            .outerjoin(GradebookEntry, and_(*conditions))
            .where(JournalStudent.id == student_id, or_(full, has_teacher_entry))
            .order_by(GradebookEntry.semester, GradebookEntry.discipline_id, GradebookEntry.id)
        )
        rows = (await self._session.execute(query)).all()
        if not rows:
            return None
        book_number, has_snapshot, _ = rows[0]
        return GradebookRead(book_number, has_snapshot, [row[2] for row in rows if row[2] is not None])

    async def import_projection(self, row: GradebookEntry | RetakeHistory | TranscriptSnapshot) -> UUID:
        """Сохранить полное состояние строки источника в транзакции вызывающего кода."""
        if not row.source.strip() or not row.external_id.strip() or row.observed_at.utcoffset() is None:
            raise ValueError("Для импорта нужна внешняя идентичность и время снимка с часовым поясом")

        model: type[GradebookEntry] | type[RetakeHistory] | type[TranscriptSnapshot]
        if isinstance(row, RetakeHistory):
            model = RetakeHistory
            owner = model.gradebook_entry_id
        else:
            model = GradebookEntry if isinstance(row, GradebookEntry) else TranscriptSnapshot
            owner = model.student_id
        protected = {"id", "local_state", "source", "external_id", owner.key}
        values = {
            column.key: getattr(row, column.key)
            for column in row.__mapper__.column_attrs
            if column.key not in {"id", "local_state"}
        }
        statement = insert(model).values(values)
        upsert = statement.on_conflict_do_update(
            index_elements=[model.source, model.external_id],
            set_={key: statement.excluded[key] for key in values.keys() - protected},
            where=and_(
                owner == statement.excluded[owner.key],
                model.observed_at < statement.excluded.observed_at,
            ),
        )
        projection_id = (await self._session.scalars(upsert.returning(model.id))).one_or_none()
        if projection_id is not None:
            return projection_id

        existing = await self._session.execute(
            select(model.id, owner).where(model.source == row.source, model.external_id == row.external_id)
        )
        projection_id, owner_id = existing.one()
        if owner_id != values[owner.key]:
            raise ValueError("Внешняя запись зачётки уже связана с другим владельцем")
        return projection_id
