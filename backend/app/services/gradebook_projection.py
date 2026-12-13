"""Наполнение зачётной книжки из подтверждённых данных локального журнала."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.domain.brs import traditional_grade_positive
from app.models.gradebook import JOURNAL_PROJECTION_SOURCE, GradebookEntry, GradebookJournalPlan
from app.models.journal import JournalStudent, Statement
from app.repositories.gradebook_repository import GradebookRepository
from app.repositories.statement_repository import StatementRepository, statement_snapshot
from app.schemas.statements import StatementResponse, StatementRow

AcademicKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
TermNumber = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
AcademicAmount = Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)]


class JournalPlanSnapshot(BaseModel):
    """Отдельно подтверждённые назначение и состав плана на момент сверки."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    plan_id: AcademicKey
    observed_at: AwareDatetime
    confirmed: bool = Field(strict=True)
    disciplines: dict[AcademicKey, list[AcademicKey]] | None

    @model_validator(mode="after")
    def validate_confirmation(self) -> "JournalPlanSnapshot":
        """Проверить явное подтверждение полноты и однозначность состава."""
        if self.confirmed != (self.disciplines is not None):
            raise ValueError("Состав передаётся только для подтверждённого полного плана")
        if self.disciplines and any(len(set(items)) != len(items) for items in self.disciplines.values()):
            raise ValueError("В составе плана повторяется идентификатор аттестации")
        return self


class JournalGradebookInput(BaseModel):
    """Серверная учебная карта одной аттестации, без оценок и ролей."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    offering_id: UUID
    period_id: UUID
    attestation_id: AcademicKey
    semester: TermNumber
    discipline_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    course: TermNumber | None = None
    control_form: AcademicKey | None = None
    hours: AcademicAmount | None = None
    credits: AcademicAmount | None = None
    statement_id: UUID | None = None
    plans: dict[UUID, JournalPlanSnapshot] = Field(default_factory=dict)


def _entry_key(student_id: UUID, study: JournalGradebookInput) -> str:
    name = f"lks:gradebook:{study.offering_id}:{study.attestation_id}:{student_id}"
    return str(uuid5(NAMESPACE_URL, name))


def _rating_identity(statement: StatementResponse) -> tuple[object, ...]:
    return (
        statement.id,
        statement.source_guid,
        statement.source_identity_hash,
        statement.version,
        statement.offering_id,
        statement.period_id,
        statement.kind,
    )


def _rating_rows(statement: StatementResponse) -> dict[str, dict[str, object]]:
    return {
        row.source_slot_id: row.model_dump(exclude={"student_name", "admitted", "final_points_entered"})
        for row in statement.rows
    }


async def _read_confirmation(
    repository: StatementRepository, study: JournalGradebookInput
) -> tuple[Statement | None, dict[UUID, tuple[StatementRow, bool]] | None]:
    if study.statement_id is None:
        return None, None
    record = await repository.get(study.statement_id)
    if (record.offering_id, record.period_id) != (study.offering_id, study.period_id):
        raise ApiError(409, "gradebook_statement_scope_mismatch", "Ведомость не относится к аттестации")
    if record.period_generation != await repository.generation(study.offering_id, study.period_id):
        raise ApiError(
            409, "gradebook_statement_obsolete", "Ведомость относится к прежнему поколению периода"
        )
    if record.status != "closed" or record.closed_at is None:
        return record, None
    saved = statement_snapshot(record)
    calculated = await repository.last_rating_snapshot(record)
    if (
        calculated is None
        or saved.source_identity_hash is None
        or _rating_identity(saved) != _rating_identity(calculated)
        or _rating_rows(saved) != _rating_rows(calculated)
    ):
        raise _unconfirmed_result()
    rows = {}
    for row in saved.rows:
        positive = traditional_grade_positive(row.final_mark)
        if (
            row.calculation_state != "calculated"
            or row.total is None
            or positive is None
            or row.student_id in rows
        ):
            raise _unconfirmed_result()
        rows[row.student_id] = (row, positive)
    return record, rows


def _unconfirmed_result() -> ApiError:
    return ApiError(
        409, "gradebook_statement_total_unconfirmed", "Итог закрытой ведомости не подтверждён общим расчётом"
    )


async def refresh_journal_gradebook(session: AsyncSession, study: JournalGradebookInput) -> int:
    """Обновить проекцию в общей транзакции с журналом и outbox."""
    statements = StatementRepository(session)
    offering = await statements.offering(study.offering_id, lock=True)
    if offering.period_id != study.period_id:
        raise ApiError(409, "gradebook_period_mismatch", "Карта зачётки не соответствует периоду журнала")
    record, confirmed_rows = await _read_confirmation(statements, study)
    if confirmed_rows is not None:
        roster = sorted(confirmed_rows)
    else:
        roster = list(
            await session.scalars(
                select(JournalStudent.id)
                .where(JournalStudent.group_id == offering.group_id)
                .order_by(JournalStudent.id)
            )
        )
    if set(study.plans) - set(roster):
        raise ApiError(409, "gradebook_plan_scope_mismatch", "Назначение плана отсутствует в составе журнала")
    if await session.scalar(
        select(GradebookEntry.id)
        .where(
            GradebookEntry.offering_id == offering.id,
            GradebookEntry.student_id.in_(roster),
            GradebookEntry.plan_attestation_id == study.attestation_id,
            GradebookEntry.source != JOURNAL_PROJECTION_SOURCE,
        )
        .limit(1)
    ):
        raise ApiError(
            409, "gradebook_attestation_source_conflict", "Аттестация уже подтверждена другим источником"
        )
    repository = GradebookRepository(session)
    for student_id, plan in sorted(study.plans.items()):
        await repository.import_journal_plan(
            GradebookJournalPlan(
                student_id=student_id,
                observed_at=plan.observed_at,
                source_plan_id=plan.plan_id,
                plan_disciplines=plan.disciplines,
            )
        )

    keys = {student_id: _entry_key(student_id, study) for student_id in roster}
    existing = {
        row.external_id: row
        for row in await session.scalars(
            select(GradebookEntry).where(
                GradebookEntry.source == JOURNAL_PROJECTION_SOURCE,
                GradebookEntry.external_id.in_(keys.values()),
            )
        )
    }
    final_rows = confirmed_rows or {}
    observation = datetime.now(UTC)
    for student_id, external_id in keys.items():
        previous_entry = existing.get(external_id)
        if record is None and previous_entry is not None and previous_entry.source_statement_id is not None:
            continue
        if (
            record is not None
            and previous_entry is not None
            and previous_entry.publication_state != "pending"
            and previous_entry.source_statement_id != str(record.id)
        ):
            raise ApiError(409, "gradebook_statement_source_conflict", "Итог относится к другой ведомости")
        final, positive = final_rows.get(student_id, (None, None))
        closed_at = record.closed_at if record is not None and final is not None else None
        if (
            previous_entry is not None
            and previous_entry.source_statement_closed_at is not None
            and closed_at is not None
            and closed_at < previous_entry.source_statement_closed_at
        ):
            raise ApiError(
                409, "gradebook_statement_obsolete", "Нельзя заменить итог более ранней ведомостью"
            )
        publication = "pending"
        if final is not None:
            publication = "published"
        elif previous_entry is not None and previous_entry.publication_state != "pending":
            publication = "correcting"
        await repository.import_projection(
            GradebookEntry(
                source=JOURNAL_PROJECTION_SOURCE,
                external_id=external_id,
                observed_at=observation,
                student_id=student_id,
                offering_id=offering.id,
                discipline_id=str(offering.curriculum_unit_id),
                discipline_name=study.discipline_name,
                plan_attestation_id=study.attestation_id,
                semester=study.semester,
                course=study.course,
                control_form=study.control_form,
                hours=study.hours,
                credits=study.credits,
                teachers=[],
                publication_state=publication,
                result_value=final.final_mark if final is not None else None,
                result_positive=positive,
                result_date=closed_at.date() if closed_at is not None else None,
                source_result_id=final.source_slot_id if final is not None else None,
                source_statement_id=str(record.id) if record is not None else None,
                source_statement_closed_at=closed_at,
            ),
            skip_unchanged=True,
        )
    return len(roster)
