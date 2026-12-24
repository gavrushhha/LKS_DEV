"""Чтение и запись локальных проекций зачётки."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import ColumnElement, Uuid, and_, case, cast, false, func, or_, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.domain.program_progress import AttestationEvidence
from app.events.gradebook import mark_gradebook_updated
from app.models.gradebook import (
    JOURNAL_PROJECTION_SOURCE,
    GradebookEntry,
    GradebookJournalPlan,
    RetakeHistory,
    TranscriptSnapshot,
)
from app.models.journal import JournalStudent, Offering, Statement
from app.models.statement_support import StatementPeriod
from app.repositories.teaching import teaches

_STATEMENT_GUID = r"^[A-Fa-f0-9]{8}(-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12}$"


@dataclass(frozen=True)
class GradebookReadScope:
    """Подтверждённая область чтения одного студента."""

    all_student_data: bool
    group_ids: frozenset[str]
    teacher_id: UUID | None
    offering_ids: frozenset[UUID] = frozenset()

    def full_student_filter(self) -> ColumnElement[bool]:
        """Ограничить полный доступ личной ролью или подтверждённой группой."""
        return true() if self.all_student_data else JournalStudent.group_id.in_(self.group_ids)


@dataclass(frozen=True)
class GradebookRead:
    """Доступные реквизиты и аттестации из одного снимка БД."""

    book_number: str | None
    has_snapshot: bool
    entries: list[GradebookEntry]
    correcting: frozenset[UUID]


@dataclass(frozen=True)
class ProgramBasis:
    """План, версия и подтверждённые аттестации из одного снимка."""

    plan: dict[str, list[str]] | None
    revision: UUID | None
    evidence: list[AttestationEvidence]


def _under_correction() -> ColumnElement[bool]:
    # Старые записи могут ссылаться на численный ID, который нельзя приводить к GUID.
    guid = case(
        (
            GradebookEntry.source_statement_id.regexp_match(_STATEMENT_GUID),
            cast(GradebookEntry.source_statement_id, Uuid),
        )
    )
    tandem_statement_changed = (
        select(1)
        .where(
            Statement.source_guid == guid,
            or_(
                Statement.status != "closed",
                Statement.source_status.is_distinct_from("closed"),
                Statement.closed_at.is_(None),
                Statement.closed_at > GradebookEntry.source_statement_closed_at,
            ),
        )
        .correlate(GradebookEntry)
        .exists()
    )
    journal_statement_current = (
        select(1)
        .select_from(Statement)
        .outerjoin(
            StatementPeriod,
            and_(
                StatementPeriod.offering_id == Statement.offering_id,
                StatementPeriod.period_id == Statement.period_id,
            ),
        )
        .where(
            Statement.id == guid,
            Statement.offering_id == GradebookEntry.offering_id,
            Statement.status == "closed",
            Statement.closed_at == GradebookEntry.source_statement_closed_at,
            or_(
                StatementPeriod.generation.is_(None),
                StatementPeriod.generation == Statement.period_generation,
            ),
        )
        .correlate(GradebookEntry)
        .exists()
    )
    return and_(
        GradebookEntry.publication_state == "published",
        or_(
            and_(GradebookEntry.source == "tandem", tandem_statement_changed),
            and_(GradebookEntry.source == JOURNAL_PROJECTION_SOURCE, ~journal_statement_current),
        ),
    )


def _progress_revision() -> ColumnElement[UUID | None]:
    return func.coalesce(TranscriptSnapshot.progress_revision, GradebookJournalPlan.progress_revision)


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
        offering_id: UUID | None = None,
    ) -> GradebookRead | None:
        """Прочитать только разрешённые аттестации и реквизиты студента."""
        full = scope.full_student_filter()
        teacher_entries = (
            GradebookEntry.offering_id.in_(select(Offering.id).where(teaches(scope.teacher_id)))
            if scope.teacher_id is not None
            else false()
        )
        scoped_entries = or_(teacher_entries, GradebookEntry.offering_id.in_(scope.offering_ids))
        has_scoped_entry = (
            select(1).where(GradebookEntry.student_id == student_id, scoped_entries).correlate(None).exists()
        )
        conditions = [GradebookEntry.student_id == JournalStudent.id, or_(full, scoped_entries)]
        if semester is not None:
            conditions.append(GradebookEntry.semester == semester)
        if discipline_id is not None:
            conditions.append(GradebookEntry.discipline_id == discipline_id)
        if offering_id is not None:
            conditions.append(GradebookEntry.offering_id == offering_id)
        query = (
            select(
                case((full, TranscriptSnapshot.book_number)),
                case((full, TranscriptSnapshot.id.is_not(None)), else_=False),
                GradebookEntry,
                _under_correction(),
            )
            .select_from(JournalStudent)
            .outerjoin(TranscriptSnapshot, TranscriptSnapshot.student_id == JournalStudent.id)
            .outerjoin(GradebookEntry, and_(*conditions))
            .where(JournalStudent.id == student_id, or_(full, has_scoped_entry))
            .order_by(GradebookEntry.semester, GradebookEntry.discipline_id, GradebookEntry.id)
        )
        rows = (await self._session.execute(query)).all()
        if not rows:
            return None
        book_number, has_snapshot, _, _ = rows[0]
        entries = [entry for _, _, entry, _ in rows if entry is not None]
        correcting = frozenset(entry.id for _, _, entry, changed in rows if entry is not None and changed)
        return GradebookRead(book_number, has_snapshot, entries, correcting)

    async def program_revision(
        self, student_id: UUID, scope: GradebookReadScope
    ) -> tuple[UUID | None] | None:
        """Прочитать версию только при полной области этого студента."""
        query = (
            select(_progress_revision())
            .select_from(JournalStudent)
            .outerjoin(TranscriptSnapshot, TranscriptSnapshot.student_id == JournalStudent.id)
            .outerjoin(GradebookJournalPlan, GradebookJournalPlan.student_id == JournalStudent.id)
            .where(JournalStudent.id == student_id, scope.full_student_filter())
        )
        row = (await self._session.execute(query)).one_or_none()
        return (row[0],) if row is not None else None

    async def program_basis(self, student_id: UUID, scope: GradebookReadScope) -> ProgramBasis | None:
        """Прочитать полный план и относящиеся к нему факты аттестаций."""
        snapshot_confirmed = TranscriptSnapshot.plan_disciplines.is_not(None)
        journal_confirmed = and_(
            GradebookJournalPlan.plan_disciplines.is_not(None),
            or_(
                TranscriptSnapshot.source_plan_id.is_(None),
                TranscriptSnapshot.source_plan_id == GradebookJournalPlan.source_plan_id,
            ),
        )
        plan = case(
            (snapshot_confirmed, TranscriptSnapshot.plan_disciplines),
            (journal_confirmed, GradebookJournalPlan.plan_disciplines),
        )
        source = case(
            (snapshot_confirmed, TranscriptSnapshot.source),
            (journal_confirmed, JOURNAL_PROJECTION_SOURCE),
        )
        compatible_journal = and_(
            snapshot_confirmed,
            journal_confirmed,
            TranscriptSnapshot.source != JOURNAL_PROJECTION_SOURCE,
            TranscriptSnapshot.source_plan_id == GradebookJournalPlan.source_plan_id,
        )
        query = (
            select(
                plan,
                _progress_revision(),
                source,
                case((compatible_journal, GradebookJournalPlan.plan_disciplines)),
                GradebookEntry.source,
                GradebookEntry.discipline_id,
                GradebookEntry.plan_attestation_id,
                case(
                    (or_(GradebookEntry.publication_state == "correcting", _under_correction()), false()),
                    (
                        GradebookEntry.publication_state == "published",
                        func.coalesce(GradebookEntry.result_positive, false()),
                    ),
                ),
            )
            .select_from(JournalStudent)
            .outerjoin(TranscriptSnapshot, TranscriptSnapshot.student_id == JournalStudent.id)
            .outerjoin(GradebookJournalPlan, GradebookJournalPlan.student_id == JournalStudent.id)
            .outerjoin(
                GradebookEntry,
                and_(
                    GradebookEntry.student_id == JournalStudent.id,
                    or_(
                        GradebookEntry.source == source,
                        and_(compatible_journal, GradebookEntry.source == JOURNAL_PROJECTION_SOURCE),
                    ),
                    GradebookEntry.plan_attestation_id.is_not(None),
                ),
            )
            .where(JournalStudent.id == student_id, scope.full_student_filter())
        )
        rows = (await self._session.execute(query)).all()
        if not rows:
            return None
        selected_plan, revision, selected_source, journal_plan, *_ = rows[0]
        matching_pairs = (
            {
                (discipline, attestation)
                for discipline, attestations in selected_plan.items()
                for attestation in attestations
                if attestation in journal_plan.get(discipline, ())
            }
            if selected_plan and journal_plan
            else set()
        )
        authoritative_pairs = {
            (discipline, attestation)
            for _, _, _, _, entry_source, discipline, attestation, result in rows
            if entry_source == selected_source and result is not None
        }
        fallback_pairs = matching_pairs - authoritative_pairs
        journal_pairs = {
            (discipline, attestation)
            for _, _, _, _, entry_source, discipline, attestation, _ in rows
            if entry_source == JOURNAL_PROJECTION_SOURCE and (discipline, attestation) in fallback_pairs
        }
        evidence = [
            AttestationEvidence(discipline, attestation, bool(result))
            for _, _, _, _, entry_source, discipline, attestation, result in rows
            if discipline is not None
            and attestation is not None
            and (
                entry_source == JOURNAL_PROJECTION_SOURCE
                if (discipline, attestation) in journal_pairs
                else entry_source == selected_source
            )
        ]
        return ProgramBasis(selected_plan, revision, evidence)

    async def import_journal_plan(self, plan: GradebookJournalPlan) -> None:
        """Сохранить план журнала отдельно и защитить несовместимые назначения."""
        await self._session.scalar(
            select(JournalStudent.id)
            .where(JournalStudent.id == plan.student_id)
            .with_for_update(key_share=True)
        )
        snapshot = await self._session.scalar(
            select(TranscriptSnapshot)
            .where(TranscriptSnapshot.student_id == plan.student_id)
            .with_for_update()
        )
        if snapshot is not None and (
            snapshot.plan_disciplines is not None
            or (snapshot.source_plan_id is not None and snapshot.source_plan_id != plan.source_plan_id)
        ):
            raise ApiError(409, "gradebook_plan_source_conflict", "У студента есть другой назначенный план")
        insertion = insert(GradebookJournalPlan).values(
            student_id=plan.student_id,
            source_plan_id=plan.source_plan_id,
            observed_at=plan.observed_at,
            plan_disciplines=plan.plan_disciplines,
        )
        upsert = insertion.on_conflict_do_update(
            index_elements=[GradebookJournalPlan.student_id],
            set_={
                "source_plan_id": insertion.excluded.source_plan_id,
                "observed_at": insertion.excluded.observed_at,
                "plan_disciplines": insertion.excluded.plan_disciplines,
            },
            where=GradebookJournalPlan.observed_at < insertion.excluded.observed_at,
        )
        if await self._session.scalar(upsert.returning(GradebookJournalPlan.student_id)) is not None:
            await mark_gradebook_updated(self._session, (plan.student_id,), "source_projection")

    async def import_projection(
        self, row: GradebookEntry | RetakeHistory | TranscriptSnapshot, *, skip_unchanged: bool = False
    ) -> UUID:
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
            # Снимок плана и итоговые строки могут импортироваться в одной транзакции.
            await self._session.scalar(
                select(JournalStudent.id)
                .where(JournalStudent.id == row.student_id)
                .with_for_update(key_share=True)
            )
        generated = {"id", "local_state", "progress_revision"}
        protected = generated | {"source", "external_id", owner.key}
        values = {
            column.key: getattr(row, column.key)
            for column in row.__mapper__.column_attrs
            if column.key not in generated
        }
        statement = insert(model).values(values)
        write_filter = and_(
            owner == statement.excluded[owner.key],
            model.observed_at < statement.excluded.observed_at,
        )
        update_keys = values.keys() - protected
        if skip_unchanged:
            write_filter = and_(
                write_filter,
                or_(
                    *(
                        getattr(model, key).is_distinct_from(statement.excluded[key])
                        for key in sorted(update_keys - {"observed_at"})
                    )
                ),
            )
        upsert = statement.on_conflict_do_update(
            index_elements=[model.source, model.external_id],
            set_={key: statement.excluded[key] for key in update_keys},
            where=write_filter,
        )
        projection_id = (await self._session.scalars(upsert.returning(model.id))).one_or_none()
        if projection_id is not None:
            student_id = (
                await self._session.scalar(
                    select(GradebookEntry.student_id).where(GradebookEntry.id == row.gradebook_entry_id)
                )
                if isinstance(row, RetakeHistory)
                else row.student_id
            )
            if student_id is not None:
                await mark_gradebook_updated(self._session, (student_id,), "source_projection")
            return projection_id

        existing = await self._session.execute(
            select(model.id, owner).where(model.source == row.source, model.external_id == row.external_id)
        )
        projection_id, owner_id = existing.one()
        if owner_id != values[owner.key]:
            raise ValueError("Внешняя запись зачётки уже связана с другим владельцем")
        return projection_id
