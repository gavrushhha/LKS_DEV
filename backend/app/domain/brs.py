"""Типизированный расчёт двух прочитанных вариантов БРС Тандема."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import floor, isfinite
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

WEIGHTED_SCRIPT = "62edfa800049d9a42cc5b6ca9d32938b"
AVERAGE_SCRIPT = "6efba394dae624a91f4c61c02400f5d0"
ALGORITHM_VERSION = "tandem-brs-1"
StatementKind = Literal["ordinary", "individual", "exam_sheet", "ppa1", "ppa2", "academic_difference"]


class RuleEvent(BaseModel):
    """Проверенная связь локального занятия с колонкой и модулем источника."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    lesson_id: UUID | None = None
    source_event_id: str = Field(pattern=r"^[1-9][0-9]*$")
    source_event_guid: UUID
    module_id: str
    kind: Literal["action", "load", "other"]
    weight: float | None = None
    weight_owner_id: str | None = None


class JournalCoefficients(BaseModel):
    """Эффективные коэффициенты с отдельными значениями отсутствия и нуля."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    answer_weight: float | None = None
    attendance_weight: float | None = None
    control_action_weight: float | None = None
    use_brs_in_session: bool | None = None
    owners: dict[str, str] = Field(default_factory=dict)


class LocalControlElement(BaseModel):
    """Локальная контрольная работа без выдуманного идентификатора Тандема."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    id: UUID
    lesson_id: UUID
    name: str = Field(min_length=1, max_length=200, pattern=r"^[^\u0000]*$")
    module_id: str = Field(min_length=1, max_length=100)
    weight: float | None = Field(default=None, ge=0, le=70)
    archived: bool = False


class GradingRules(BaseModel):
    """Снимок выбранного скрипта и настроек с внешней идентичностью."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    script_hash: Literal["62edfa800049d9a42cc5b6ca9d32938b", "6efba394dae624a91f4c61c02400f5d0"]
    source_journal_id: str = Field(pattern=r"^[1-9][0-9]*$")
    source_journal_guid: UUID
    source_period_id: str = Field(pattern=r"^[1-9][0-9]*$")
    source_period_guid: UUID
    source_registry_part_guid: UUID
    source_registry_guid: UUID
    source_orgunit_id: str = Field(pattern=r"^[1-9][0-9]*$")
    source_settings_id: str = Field(pattern=r"^[1-9][0-9]*$")
    orgunit_path: tuple[str, ...]
    grade_scale: Literal["SCALE_2", "SCALE_5"]
    coefficients: JournalCoefficients
    events: tuple[RuleEvent, ...]
    origin: Literal["tandem_import", "local_draft", "local_approved"] = "tandem_import"
    local_revision_id: UUID | None = None
    local_controls: tuple[LocalControlElement, ...] = ()
    archived_controls: tuple[UUID, ...] = ()
    control_labels: dict[UUID, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_mapping(self) -> "GradingRules":
        """Отклонить неоднозначную идентичность занятия или колонки источника."""
        mapped = [e.lesson_id for e in self.events if e.lesson_id is not None]
        mapped.extend(e.lesson_id for e in self.local_controls)
        if len(set(mapped)) != len(mapped):
            raise ValueError("Занятие имеет несколько событий БРС")
        if len({e.source_event_id for e in self.events}) != len(self.events):
            raise ValueError("Колонка источника связана с несколькими занятиями")
        if self.source_orgunit_id not in self.orgunit_path:
            raise ValueError("Выбранное подразделение не входит в проверенный путь настроек")
        identifiers = [e.source_event_guid for e in self.events] + [e.id for e in self.local_controls]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("Идентификаторы элементов должны быть уникальны")
        actions = {e.source_event_guid for e in self.events if e.kind == "action"}
        if not set(self.archived_controls) <= actions or not set(self.control_labels) <= actions:
            raise ValueError("Неизвестный исходный элемент контроля")
        return self


@dataclass(frozen=True)
class CalculationEvent:
    """Колонка расчёта с явным локальным либо исходным пространством идентификаторов."""

    lesson_id: UUID | None
    event_id: str
    module_id: str
    kind: Literal["action", "load", "other"]
    weight: float | None
    archived: bool = False


def calculation_events(rules: GradingRules) -> tuple[CalculationEvent, ...]:
    """Сохранить все привязки занятий для посещаемости, включая архивные работы."""
    return tuple(
        CalculationEvent(
            e.lesson_id,
            e.source_event_id,
            e.module_id,
            e.kind,
            e.weight,
            e.source_event_guid in rules.archived_controls,
        )
        for e in rules.events
    ) + tuple(
        CalculationEvent(e.lesson_id, f"local:{e.id}", e.module_id, "action", e.weight, e.archived)
        for e in rules.local_controls
    )


def active_events(rules: GradingRules) -> tuple[CalculationEvent, ...]:
    """Выбрать только активные колонки оценок."""
    return tuple(event for event in calculation_events(rules) if not event.archived)


@dataclass(frozen=True)
class Mark:
    """Нормализованная запись одной разрешённой колонки без персональных данных."""

    event_id: str
    module_id: str
    kind: Literal["action", "load", "other"]
    grade: float | None
    absent: bool | None = None
    valid_absence: bool = False
    weight: float | None = None


@dataclass(frozen=True)
class CurrentRating:
    """Текущий результат скрипта и показатели посещаемости источника."""

    rating: float | None
    average: float | None
    module_ratings: Mapping[str, float | None]
    absences: int
    attendance_points: float | None
    attendance_percent: float | None
    absence_fraction: float | None
    marks_count: int
    source_allowed: bool | None
    below_admission: bool | None


@dataclass(frozen=True)
class SessionRating:
    """Итоговый расчёт без записи или автоматического обновления ведомости."""

    rating: float | None
    traditional_grade: str | None
    current_rating: float | None
    state: Literal["calculated", "missing_final_control", "empty"]
    positive: bool | None = None


def java_round(value: float) -> int:
    """Повторить Math.round для конечного double с направлением половины к плюс бесконечности."""
    if not isfinite(value):
        raise ValueError("Расчёт требует конечного числа")
    if value >= 2**63 - 1:
        return 2**63 - 1
    if value <= -(2**63):
        return -(2**63)
    lower = floor(value)
    return lower + int(value - lower >= 0.5)


def java_stream_sum(values: Iterable[float]) -> float:
    """Повторить компенсационное суммирование последовательного Java DoubleStream."""
    total = 0.0
    error = 0.0
    for value in values:
        adjusted = value - error
        combined = total + adjusted
        error = (combined - total) - adjusted
        total = combined
    return total - error


def _ordered_sum(values: Iterable[float]) -> float:
    result = 0.0
    for value in values:
        result += value
    return result


def current_rating(rules: GradingRules, marks: tuple[Mark, ...]) -> CurrentRating:
    """Рассчитать текущий рейтинг выбранного варианта без общего средневзвешенного."""
    for mark in marks:
        if mark.grade is not None and not isfinite(mark.grade):
            raise ValueError("Оценка должна быть конечной")
        if rules.script_hash == WEIGHTED_SCRIPT and mark.grade is not None and not 0 <= mark.grade <= 10:
            raise ValueError("Взвешенный скрипт допускает оценки от 0 до 10")
    grades = [m.grade for m in marks if m.grade is not None]
    average = _ordered_sum(grades) / len(grades) if grades else None
    # Уважительное отсутствие исключается из посещаемости взвешенного скрипта.
    absent = sum(m.absent is True and not m.valid_absence for m in marks)
    attended = sum(m.absent is False for m in marks)
    denominator = absent + attended
    fraction = absent / denominator if denominator else None
    if rules.script_hash == AVERAGE_SCRIPT:
        modules = {m.module_id for m in marks} | {event.module_id for event in rules.events}
        module_ratings = {}
        for module in modules:
            values = [m.grade for m in marks if m.module_id == module and m.grade is not None]
            module_ratings[module] = _ordered_sum(values) / len(values) if values else None
        load_absences = sum(m.kind == "load" and m.absent is True for m in marks)
        # Непустая средняя определяет допуск в этом скрипте; null не заменяется нулём.
        return CurrentRating(
            average,
            average,
            module_ratings,
            load_absences,
            None,
            None,
            fraction,
            len(grades),
            average >= 3 if average is not None else None,
            average < 3 if average is not None else None,
        )
    actions: dict[str, float] = {}
    for mark in marks:
        if mark.kind == "action":
            contribution = (
                mark.grade * mark.weight * 0.01 if mark.grade is not None and mark.weight is not None else 0.0
            )
            actions[mark.module_id] = actions.get(mark.module_id, 0.0) + contribution
    modules_weighted = {
        module: min(java_round(value * 100.0) / 100.0, 10.0) for module, value in actions.items()
    }
    load_grades = [m.grade for m in marks if m.kind == "load" and m.grade is not None]
    load_average = java_stream_sum(load_grades) / len(load_grades) if load_grades else 0.0
    coefficients = rules.coefficients
    load_points = (
        load_average * coefficients.answer_weight * 0.01 if coefficients.answer_weight is not None else 0.0
    )
    proportion = attended / denominator if denominator else 0.0
    attendance_points = (
        min(proportion * coefficients.attendance_weight * 0.1, 10.0)
        if coefficients.attendance_weight is not None
        else 0.0
    )
    attendance_percent = (
        float(java_round(proportion * 100.0)) if coefficients.attendance_weight is not None else 0.0
    )
    result = min(
        java_round((java_stream_sum(modules_weighted.values()) + load_points + attendance_points) * 10.0)
        / 10.0,
        10.0,
    )
    # source_allowed=true не доказывает отсутствие риска недопуска по бизнес-правилу.
    return CurrentRating(
        result,
        average,
        modules_weighted,
        absent,
        attendance_points,
        attendance_percent,
        fraction,
        len(grades),
        True,
        None,
    )


def traditional_grade_positive(grade: str | None) -> bool | None:
    """Определить положительность сохранённого итога общей шкалы БРС."""
    if grade in {"Зачтено", "5", "4", "3"}:
        return True
    if grade in {"Не зачтено", "2"}:
        return False
    return None


def session_rating(
    rules: GradingRules,
    current: float | None,
    final_points: float | None,
    statement_kind: StatementKind = "ordinary",
) -> SessionRating:
    """Рассчитать отдельный итог с явным исключением текущего рейтинга для двух видов ведомостей."""
    use_current = statement_kind not in {"ppa2", "academic_difference"}
    current_value = current if use_current else None
    if rules.script_hash == AVERAGE_SCRIPT:
        value = final_points if final_points is not None else current_value
    else:
        if final_points is None:
            return SessionRating(None, None, current_value, "missing_final_control")
        # В прочитанном Groovy false ?: true также даёт true; не «исправлять» этот вариант молча.
        weight = rules.coefficients.control_action_weight or 0.0
        value = min(float(java_round((current_value or 0.0) + final_points * weight * 0.01)), 10.0)
    if value is None:
        return SessionRating(None, None, current_value, "empty")
    if not isfinite(value):
        raise ValueError("Итоговая оценка должна быть конечной")
    if rules.grade_scale == "SCALE_2":
        threshold = 5.0 if rules.script_hash == WEIGHTED_SCRIPT else 3.0
        grade = "Зачтено" if value >= threshold else "Не зачтено"
    else:
        bounds = (8.0, 6.0, 4.0) if rules.script_hash == WEIGHTED_SCRIPT else (4.5, 3.5, 3.0)
        grade = (
            "5" if value >= bounds[0] else "4" if value >= bounds[1] else "3" if value >= bounds[2] else "2"
        )
    return SessionRating(value, grade, current_value, "calculated", traditional_grade_positive(grade))
