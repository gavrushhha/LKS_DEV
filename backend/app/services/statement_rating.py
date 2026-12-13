"""Явное обновление ведомости общим ядром БРС по проверенным связям."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Never
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.domain.brs import StatementKind, session_rating
from app.domain.statement_identity import statement_identity_digest
from app.integrations.strict_json import load_unique_json
from app.repositories.statement_rating import StatementRatingRepository
from app.schemas.statements import RATING_KINDS, SourceStatement, StatementMasterVersion
from app.services.brs_calculation import TandemSummaryCalculation

KINDS: dict[str, StatementKind] = {
    "regular": "ordinary",
    "individual": "individual",
    "exam_sheet": "exam_sheet",
    "retake_1": "ppa1",
    "retake_2": "ppa2",
    "academic_difference": "academic_difference",
}


class RatingSlotBinding(BaseModel):
    """Подтверждённая идентичность строки и отдельные баллы итогового контроля."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    student_id: UUID
    group_id: str
    source_wpe_id: str = Field(pattern=r"^[1-9][0-9]*$")
    source_wpe_guid: UUID
    final_points: float | None

    @field_validator("final_points", mode="before")
    @classmethod
    def validate_points(cls, value: object) -> object:
        """Принять только конечное JSON-число или явное отсутствие результата."""
        if value is not None and type(value) not in {int, float}:
            raise ValueError("Баллы должны быть JSON-числом или null")
        return value


class StatementRatingBinding(BaseModel):
    """Снимок карты с конкретной предметной версией и отпечатком правил."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source_statement_guid: UUID
    statement_version: StatementMasterVersion
    offering_id: UUID
    period_id: UUID
    source_journal_guid: UUID
    source_period_guid: UUID
    rule_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    slots: dict[str, RatingSlotBinding]


@dataclass(frozen=True)
class RatedStatement:
    """Итоги общего расчёта и их положительность по строкам ведомости."""

    statement: SourceStatement
    positive_by_slot: dict[str, bool]


class TandemStatementRating:
    """Адаптер общего расчёта БРС без собственного вывода формулы и привязок."""

    def __init__(self, bindings_file: str | None) -> None:
        """Принять путь к проверенной карте; сессия принадлежит текущему запросу."""
        self._bindings_file = bindings_file

    async def refresh(self, current: SourceStatement, *, session: AsyncSession) -> SourceStatement:
        """Рассчитать только явную команду внутри транзакции ведомости."""
        return (await self.calculate(current, session=session)).statement

    async def calculate(self, current: SourceStatement, *, session: AsyncSession) -> RatedStatement:
        """Получить общий расчёт для ведомости и зачётной книжки."""
        try:
            if not self._bindings_file:
                raise ValueError("Нет карты")
            raw = load_unique_json(
                await asyncio.to_thread(Path(self._bindings_file).read_text, encoding="utf-8-sig")
            )
            binding = StatementRatingBinding.model_validate(raw[str(current.source_guid)])
        except (OSError, ValueError, KeyError, TypeError, ValidationError) as exc:
            raise ApiError(
                503, "statement_rating_mapping_unavailable", "Нет проверенной карты расчёта ведомости"
            ) from exc
        if current.source_identity_hash is None or current.source_identity_hash != statement_identity_digest(
            binding.source_statement_guid,
            binding.statement_version,
            binding.source_journal_guid,
            binding.source_period_guid,
            {
                slot: (row.student_id, row.group_id, row.source_wpe_id, row.source_wpe_guid)
                for slot, row in binding.slots.items()
            },
        ):
            self._invalid()
        inputs = await StatementRatingRepository(session).read(
            current.offering_id, tuple(row.student_id for row in current.rows)
        )
        checked = inputs.rules
        if checked is None:
            raise ApiError(503, "brs_rules_unavailable", "Проверенные правила БРС не импортированы")
        if (
            (binding.source_statement_guid, binding.statement_version, binding.offering_id, binding.period_id)
            != (current.source_guid, current.version, current.offering_id, current.period_id)
            or binding.source_period_guid != current.period_id
            or checked.rules.source_journal_guid != binding.source_journal_guid
            or checked.rules.source_period_guid != binding.source_period_guid
            or checked.revision != binding.rule_revision
            or set(binding.slots) != {row.source_slot_id for row in current.rows}
            or len({row.student_id for row in current.rows}) != len(current.rows)
        ):
            self._invalid()
        students_by_id = {student.id: student for student in inputs.students}
        links_by_id = {link.student_id: link for link in inputs.student_links}
        for row in current.rows:
            slot = binding.slots[row.source_slot_id]
            student, link = students_by_id.get(row.student_id), links_by_id.get(row.student_id)
            if (
                student is None
                or link is None
                or slot.student_id != row.student_id
                or slot.group_id != row.group_id
                or student.group_id != row.group_id
                or link.source_student_guid != student.id
                or link.source_group_id != row.group_id
                or link.source_journal_guid != binding.source_journal_guid
                or link.source_wpe_id != slot.source_wpe_id
                or link.source_wpe_guid != slot.source_wpe_guid
            ):
                self._invalid()
        lesson_ids = {lesson.id for lesson in inputs.lessons}
        if any(
            event.lesson_id is None or event.lesson_id not in lesson_ids for event in checked.rules.events
        ):
            self._invalid()
        calculated = (
            {UUID(row.student.id): row for row in await TandemSummaryCalculation().calculate(inputs)}
            if current.kind in RATING_KINDS
            else {}
        )
        rows = []
        positive_by_slot: dict[str, bool] = {}
        try:
            for row in current.rows:
                final_points = (
                    row.final_points
                    if row.final_points_entered
                    else binding.slots[row.source_slot_id].final_points
                )
                result = session_rating(
                    checked.rules,
                    calculated[row.student_id].brs_points if current.kind in RATING_KINDS else None,
                    final_points,
                    KINDS[current.kind],
                )
                if result.state != "calculated" or result.positive is None:
                    self._invalid()
                positive_by_slot[row.source_slot_id] = result.positive
                rows.append(
                    row.model_copy(
                        update={
                            "current_rating": str(result.current_rating)
                            if result.current_rating is not None
                            else None,
                            "total": str(result.rating),
                            "final_mark": result.traditional_grade,
                            "final_points": final_points,
                            "calculation_state": "calculated",
                            "calculation_points": final_points,
                        }
                    )
                )
        except (ValueError, OverflowError, KeyError) as exc:
            raise ApiError(
                503, "statement_rating_data_inconsistent", "Нельзя рассчитать итог по проверенным данным"
            ) from exc
        return RatedStatement(current.model_copy(update={"rows": rows}, deep=True), positive_by_slot)

    @staticmethod
    def _invalid() -> Never:
        raise ApiError(
            503,
            "statement_rating_mapping_inconsistent",
            "Привязки расчёта ведомости устарели или неоднозначны",
        )
