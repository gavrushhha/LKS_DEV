"""Штатный расчёт сводки над текущими разрешёнными записями локального журнала."""

from collections import Counter
from time import perf_counter
from uuid import UUID

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.domain.brs import ALGORITHM_VERSION, AVERAGE_SCRIPT, Mark, current_rating
from app.models.journal import Attendance, Grade
from app.repositories.journal_summary import SummaryInputs
from app.schemas.common import Ref
from app.schemas.summary import RiskReason, StudentSummary

logger = get_logger(__name__)
_metrics: Counter[str] = Counter()


def calculation_metrics() -> dict[str, int]:
    """Получить счётчики вычислений без оценок и идентификаторов студентов."""
    return dict(_metrics)


def assess_risk(
    below_admission: bool | None, absences: int | None, total_lessons: int | None
) -> tuple[bool | None, list[RiskReason]]:
    """Объединить доказанные ветки OR, сохранив неизвестность непринятых правил."""
    if absences is not None and total_lessons is not None and not 0 <= absences <= total_lessons:
        raise ValueError("Числитель пропусков должен входить в согласованный знаменатель")
    over_quarter = 4 * absences > total_lessons if absences is not None and total_lessons else None
    if over_quarter is True or below_admission is True:
        return True, []
    if over_quarter is False and below_admission is False:
        return False, []
    reasons: list[RiskReason] = []
    if over_quarter is None:
        reasons.append("absence_denominator_zero" if total_lessons == 0 else "absence_basis_unconfirmed")
    if below_admission is None:
        reasons.append("admission_policy_unconfirmed")
    return None, reasons


class TandemSummaryCalculation:
    """Проверенные варианты скрипта с актуальными Grade/Attendance и явным unknown risk."""

    async def calculate(self, inputs: SummaryInputs) -> list[StudentSummary]:
        """Вычислить текущий рейтинг без чтения чужих строк или изменения ведомости."""
        started = perf_counter()
        checked = inputs.rules
        if checked is None:
            _metrics["brs_rules_unavailable_total"] += 1
            logger.warning("brs_rules_unavailable", reason="missing_snapshot")
            raise ApiError(
                503, "brs_rules_unavailable", "Для дисциплины ещё не импортированы проверенные правила БРС"
            )
        rules = checked.rules
        links = {link.student_id: link for link in inputs.student_links}
        if any(
            student.id not in links
            or links[student.id].source_student_guid != student.id
            or links[student.id].source_journal_guid != rules.source_journal_guid
            or links[student.id].source_group_id != student.group_id
            for student in inputs.students
        ):
            raise ApiError(
                503, "brs_mapping_inconsistent", "Строка студента не связана с контингентом источника"
            )
        events = {event.lesson_id: event for event in rules.events if event.lesson_id is not None}
        grades: dict[tuple[UUID, UUID], Grade] = {}
        attendance: dict[tuple[UUID, UUID], Attendance] = {}
        try:
            for grade in inputs.grades:
                # Итоговая оценка ведомости не является текущей оценкой колонки журнала.
                if grade.grade_type not in {"current", "control"}:
                    continue
                if grade.lesson_id is None or grade.lesson_id not in events:
                    raise ValueError("Оценка не связана с колонкой источника")
                key = (grade.student_id, grade.lesson_id)
                if key in grades:
                    raise ValueError("Несколько оценок соответствуют одной колонке источника")
                grades[key] = grade
            for mark in inputs.attendance:
                if mark.lesson_id not in events or mark.status not in {"present", "absent", "late"}:
                    raise ValueError("Посещаемость не связана с поддерживаемой колонкой источника")
                attendance[(mark.student_id, mark.lesson_id)] = mark
            rows = []
            for student in inputs.students:
                marks = []
                lates = 0
                for lesson_id, event in events.items():
                    current_grade = grades.get((student.id, lesson_id))
                    absence = attendance.get((student.id, lesson_id))
                    if current_grade is None and absence is None:
                        continue
                    if absence is not None and absence.status == "late":
                        lates += 1
                    marks.append(
                        Mark(
                            event.source_event_id,
                            event.module_id,
                            event.kind,
                            float(current_grade.value) if current_grade is not None else None,
                            absence.status == "absent" if absence is not None else None,
                            absence.absence_valid if absence is not None else False,
                            event.weight,
                        )
                    )
                computed = current_rating(rules, tuple(marks))
                # Знаменатель и уважительные причины для бизнес-risk пока не утверждены.
                # Источниковая доля посещаемости не становится этим правилом по аналогии.
                risk, reasons = assess_risk(computed.below_admission, None, None)
                if rules.script_hash == AVERAGE_SCRIPT and computed.average is None:
                    reasons.remove("admission_policy_unconfirmed")
                    reasons.append("empty_average_policy_unconfirmed")
                rows.append(
                    StudentSummary(
                        student=Ref(id=str(student.id), name=student.name),
                        avg=computed.average,
                        brs_points=computed.rating,
                        grades_count=computed.marks_count,
                        absences=computed.absences,
                        lates=lates,
                        risk=risk,
                        risk_status="unknown" if risk is None else "known",
                        risk_reasons=reasons,
                        calculation_status="partial" if risk is None else "calculated",
                        source_allowed=computed.source_allowed,
                        script_hash=rules.script_hash,
                        rule_revision=checked.revision,
                        rule_imported_at=checked.imported_at,
                        module_ratings=dict(computed.module_ratings),
                        attendance_points=computed.attendance_points,
                        attendance_percent=computed.attendance_percent,
                    )
                )
        except (ValueError, OverflowError) as exc:
            _metrics["brs_calculation_invalid_total"] += 1
            logger.warning(
                "brs_calculation_invalid", error_type=type(exc).__name__, script_hash=rules.script_hash
            )
            raise ApiError(
                503, "brs_data_inconsistent", "Данные журнала не соответствуют привязанным правилам БРС"
            ) from exc
        _metrics["brs_calculations_total"] += 1
        _metrics["brs_partial_rows_total"] += sum(row.risk is None for row in rows)
        logger.info(
            "brs_calculated",
            algorithm=ALGORITHM_VERSION,
            script_hash=rules.script_hash,
            revision=checked.revision,
            records=len(rows),
            duration_ms=round((perf_counter() - started) * 1000, 3),
        )
        return rows
