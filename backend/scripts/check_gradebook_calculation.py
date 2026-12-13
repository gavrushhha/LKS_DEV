"""Сверка обезличенного HTTP-снимка зачётки с общим ядром БРС."""

import argparse
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.brs import (
    ALGORITHM_VERSION,
    GradingRules,
    Mark,
    StatementKind,
    current_rating,
    session_rating,
)
from app.schemas.gradebook import GradebookPublicationState, GradebookResult

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/gradebook_calculation.json"


class CalculationCase(BaseModel):
    """Независимо заданный синтетический итог и входы общего расчёта."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    id: str = Field(pattern=r"^[a-z][a-z0-9_]+$")
    rules: str
    marks: tuple[Mark, ...]
    statement_kind: StatementKind
    final_points: float | None
    expected_current: float | None
    expected_rating: float | None
    publication_state: GradebookPublicationState
    source_result: GradebookResult | None

    @model_validator(mode="after")
    def validate_publication(self) -> "CalculationCase":
        """Потребовать результат только для опубликованной закрытой аттестации."""
        if (self.publication_state == GradebookPublicationState.PUBLISHED) != (
            self.source_result is not None
        ):
            raise ValueError("Результат должен соответствовать состоянию публикации")
        return self


class CalculationFixtures(BaseModel):
    """Полный контрольный набор без персональных данных и внешних подключений."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    rules: dict[str, GradingRules]
    cases: list[CalculationCase] = Field(min_length=10)

    @model_validator(mode="after")
    def validate_cases(self) -> "CalculationFixtures":
        """Отклонить повторные случаи и отсутствующие снимки правил."""
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("Идентификаторы случаев должны быть уникальны")
        if any(case.rules not in self.rules for case in self.cases):
            raise ValueError("Правила случая отсутствуют в наборе")
        return self


class Observation(BaseModel):
    """Безличные поля фактического HTTP-ответа одного контрольного случая."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    publication_state: GradebookPublicationState
    status_label: str | None
    result: GradebookResult | None


class Difference(BaseModel):
    """Расхождение одного поля синтетического случая."""

    field: str
    expected: object
    actual: object


class CaseComparison(BaseModel):
    """Результат сверки отображения с итоговым расчётом и исходной записью."""

    id: str
    script_hash: str
    statement_kind: StatementKind
    current_rating: float | None
    session_rating: float | None
    core_grade: str | None
    differences: list[Difference]

    def check(self, field: str, expected: object, observed: object) -> None:
        """Зафиксировать несовпадение поля без изменения исходных значений."""
        if expected != observed:
            self.differences.append(Difference(field=field, expected=expected, actual=observed))


class ReconciliationReport(BaseModel):
    """Машиночитаемый diff для артефакта CI, включая ошибки входного снимка."""

    schema_version: int = 1
    algorithm: str = ALGORITHM_VERSION
    status: Literal["matched", "mismatch", "invalid_input"]
    input_error: str | None = None
    differences: list[Difference] = Field(default_factory=list)
    cases: list[CaseComparison] = Field(default_factory=list)


def reconcile(fixtures: CalculationFixtures, observations: list[Observation]) -> ReconciliationReport:
    """Сверить полный HTTP-набор без изменения оценок и дублирования формулы БРС."""
    report = ReconciliationReport(status="matched")
    actual = {row.id: row for row in observations}
    expected_ids = {case.id for case in fixtures.cases}
    if len(actual) != len(observations) or set(actual) != expected_ids:
        report.differences.append(
            Difference(
                field="case_ids", expected=sorted(expected_ids), actual=[row.id for row in observations]
            )
        )
    for case in fixtures.cases:
        rules = fixtures.rules[case.rules]
        current = current_rating(rules, case.marks)
        final = session_rating(rules, current.rating, case.final_points, case.statement_kind)
        compared = CaseComparison(
            id=case.id,
            script_hash=rules.script_hash,
            statement_kind=case.statement_kind,
            current_rating=current.rating,
            session_rating=final.rating,
            core_grade=final.traditional_grade,
            differences=[],
        )

        compared.check("core.current_rating", case.expected_current, current.rating)
        compared.check("core.session_rating", case.expected_rating, final.rating)
        if case.source_result is not None:
            compared.check("source.value", final.traditional_grade, case.source_result.value)
            compared.check(
                "source.positive",
                final.traditional_grade in {"3", "4", "5", "Зачтено"},
                case.source_result.positive,
            )
        row = actual.get(case.id)
        if row is not None:
            compared.check("http.publication_state", case.publication_state, row.publication_state)
            compared.check(
                "http.status_label",
                "На исправлении" if case.publication_state == GradebookPublicationState.CORRECTING else None,
                row.status_label,
            )
            compared.check(
                "http.result",
                case.source_result.model_dump(mode="json") if case.source_result is not None else None,
                row.result.model_dump(mode="json") if row.result is not None else None,
            )
        report.cases.append(compared)
    if report.differences or any(case.differences for case in report.cases):
        report.status = "mismatch"
    return report


def main() -> int:
    """Сохранить diff и вернуть ненулевой код при любом расхождении или неполном входе."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        fixtures = CalculationFixtures.model_validate_json(args.fixtures.read_text(encoding="utf-8"))
        raw = json.loads(args.observations.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("Ожидается список HTTP-наблюдений")
        observations = [Observation.model_validate(row) for row in raw]
        report = reconcile(fixtures, observations)
    except (OSError, ValueError, TypeError) as exc:
        report = ReconciliationReport(status="invalid_input", input_error=type(exc).__name__)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(f"Сверка зачётки: {report.status}; случаев: {len(report.cases)}")
    return 0 if report.status == "matched" else 1


if __name__ == "__main__":
    raise SystemExit(main())
