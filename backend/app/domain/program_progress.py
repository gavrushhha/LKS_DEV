"""Правила завершения дисциплин назначенного учебного плана."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum


class ProgramProgressStatus(StrEnum):
    """Доступность знаменателя для расчёта прогресса."""

    AVAILABLE = "available"
    EMPTY_PLAN = "empty_plan"
    PLAN_UNAVAILABLE = "plan_unavailable"


@dataclass(frozen=True)
class AttestationEvidence:
    """Подтверждённое соответствие записи зачётки аттестации плана."""

    discipline_id: str
    attestation_id: str
    passed: bool


@dataclass(frozen=True)
class ProgramProgress:
    """Готовый процент завершения дисциплин."""

    percent: float | None
    status: ProgramProgressStatus


def calculate_program_progress(
    plan: Mapping[str, Sequence[str]] | None, evidence: Iterable[AttestationEvidence]
) -> ProgramProgress:
    """Посчитать долю дисциплин со всеми положительными закрытыми аттестациями."""
    if plan is None:
        return ProgramProgress(None, ProgramProgressStatus.PLAN_UNAVAILABLE)
    if not plan:
        return ProgramProgress(None, ProgramProgressStatus.EMPTY_PLAN)

    passed: dict[tuple[str, str], bool] = {}
    for item in evidence:
        key = (item.discipline_id, item.attestation_id)
        # Противоречащие друг другу факты не подтверждают завершение.
        passed[key] = passed.get(key, True) and item.passed
    completed = sum(
        bool(required) and all(passed.get((discipline, attestation), False) for attestation in required)
        for discipline, required in plan.items()
    )
    percent = (Decimal(completed) * 100 / len(plan)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if completed < len(plan):
        percent = min(percent, Decimal("99.99"))
    return ProgramProgress(float(percent), ProgramProgressStatus.AVAILABLE)
