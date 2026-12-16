"""Факты посещаемости и прежний расчёт, не определяющий бизнес-риск без политики дисциплины."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.domain.brs import GradingRules

RISK_POLICY_VERSION = "unconfirmed-20261214"


class BasisRecord(Protocol):
    """Подтверждённые факты завершения и обязательности занятия."""

    is_class: bool | None
    required: bool | None
    cancelled: bool | None
    completed: bool | None
    completed_at: datetime | None
    revision: str
    provenance: str


class AttendanceRecord(Protocol):
    """Локальная отметка без предположения об обязательности занятия."""

    status: str
    absence_valid: bool


@dataclass(frozen=True)
class AbsenceRisk:
    """Доказанная ветка риска и границы неизвестного основания."""

    value: bool | None
    numerator: int
    denominator: int
    unknown_lessons: int
    unmarked_lessons: int
    revisions: tuple[str, ...]
    provenance: tuple[str, ...]


def valid_absence(mark: AttendanceRecord) -> bool:
    """Учесть уважительные статусы и подтверждённую причину обычного пропуска."""
    return mark.status in {"excused", "sick"} or (mark.status == "absent" and mark.absence_valid)


def absence_risk(
    rules: GradingRules,
    basis: dict[UUID, BasisRecord],
    attendance: dict[UUID, AttendanceRecord],
    lesson_ids: frozenset[UUID],
    future_lessons: frozenset[UUID],
    now: datetime,
) -> AbsenceRisk:
    """Использовать только подтверждённые занятия и доказать true даже при благоприятных неизвестных."""
    numerator = denominator = unknown = unmarked = 0
    revisions: set[str] = set()
    provenance: set[str] = set()
    unknown += sum(event.lesson_id is None and event.kind == "load" for event in rules.events)
    unknown += len({event.lesson_id for event in rules.events if event.lesson_id is not None} - lesson_ids)
    # Business-risk охватывает весь доступный локальный журнал, включая extra.
    for lesson_id in lesson_ids:
        if lesson_id in future_lessons:
            continue
        confirmed = basis.get(lesson_id)
        if confirmed is None:
            unknown += 1
            continue
        revisions.add(confirmed.revision)
        provenance.add(confirmed.provenance)
        if confirmed.is_class is False or confirmed.required is False or confirmed.cancelled is True:
            continue
        if confirmed.completed is False:
            continue
        if (
            confirmed.is_class is not True
            or confirmed.required is not True
            or confirmed.cancelled is not False
            or confirmed.completed is not True
            or confirmed.completed_at is None
            or confirmed.completed_at > now
        ):
            unknown += 1
            continue
        mark = attendance.get(lesson_id)
        if mark is not None and valid_absence(mark):
            continue
        denominator += 1
        if mark is None:
            unmarked += 1
        elif mark.status == "absent":
            numerator += 1
    value: bool | None
    if 4 * numerator > denominator + unknown:
        value = True
    elif denominator == 0 or unknown or unmarked:
        value = None
    else:
        value = False
    return AbsenceRisk(
        value, numerator, denominator, unknown, unmarked, tuple(sorted(revisions)), tuple(sorted(provenance))
    )
