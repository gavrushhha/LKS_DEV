"""Контроль полноты сверки зачётки и ненулевого кода при искусственном расхождении."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT
from app.schemas.gradebook import GradebookPublicationState
from scripts.check_gradebook_calculation import FIXTURES, CalculationFixtures, Observation, reconcile


@pytest.fixture
def comparison():
    """Прочитать фиксированные эталоны без вычисления ожидаемых значений ядром."""
    fixtures = CalculationFixtures.model_validate_json(FIXTURES.read_text(encoding="utf-8"))
    observations = [
        Observation(
            id=case.id,
            publication_state=case.publication_state,
            status_label="На исправлении"
            if case.publication_state == GradebookPublicationState.CORRECTING
            else None,
            result=case.source_result,
        )
        for case in fixtures.cases
    ]
    return fixtures, observations


def test_fixture_coverage_and_fixed_values(comparison):
    """Проверить оба скрипта, шесть видов ведомостей, null и все состояния публикации."""
    fixtures, observations = comparison
    assert len(fixtures.cases) >= 10
    assert {rule.script_hash for rule in fixtures.rules.values()} == {WEIGHTED_SCRIPT, AVERAGE_SCRIPT}
    assert {case.statement_kind for case in fixtures.cases} == {
        "ordinary",
        "individual",
        "exam_sheet",
        "ppa1",
        "ppa2",
        "academic_difference",
    }
    assert {case.publication_state for case in fixtures.cases} == set(GradebookPublicationState)
    assert reconcile(fixtures, observations).status == "matched"


@pytest.mark.parametrize(
    "mutation", ["missing", "extra", "duplicate", "value", "positive", "date", "publication", "label"]
)
def test_corrupted_observation_fails_comparison(comparison, mutation):
    """Выявить неполный снимок, повтор и каждое значимое поле ответа."""
    fixtures, observations = comparison
    rows = [row.model_dump(mode="json") for row in observations]
    if mutation == "missing":
        rows.pop()
    elif mutation == "extra":
        rows.append({**rows[0], "id": "unexpected"})
    elif mutation == "duplicate":
        rows.append(rows[0])
    elif mutation in {"value", "positive", "date"}:
        rows[0]["result"][mutation] = {"value": "2", "positive": False, "date": "2026-12-11"}[mutation]
    elif mutation == "publication":
        rows[0]["publication_state"] = "pending"
    else:
        rows[0]["status_label"] = "На исправлении"
    assert reconcile(fixtures, [Observation.model_validate(row) for row in rows]).status == "mismatch"


def test_expected_source_value_is_not_calculated_from_core(comparison):
    """Обнаружить изменение эталонной оценки и численного результата при неизменном HTTP."""
    fixtures, observations = comparison
    cases = fixtures.model_dump(mode="json")
    cases["cases"][0]["expected_rating"] = 9
    cases["cases"][0]["source_result"]["value"] = "4"
    report = reconcile(CalculationFixtures.model_validate(cases), observations)
    assert report.status == "mismatch"
    assert {diff.field for diff in report.cases[0].differences} >= {"core.session_rating", "source.value"}


def test_incomplete_fixture_is_rejected(comparison):
    """Запретить сокращение обязательного набора ниже десяти случаев и повторные ID."""
    fixtures, _ = comparison
    raw = fixtures.model_dump(mode="json")
    raw["cases"] = raw["cases"][:9]
    with pytest.raises(ValidationError):
        CalculationFixtures.model_validate(raw)
    raw["cases"] = [raw["cases"][0]] * 10
    with pytest.raises(ValidationError):
        CalculationFixtures.model_validate(raw)


@pytest.mark.parametrize(
    "mode,exit_code,status",
    [("matched", 0, "matched"), ("mismatch", 1, "mismatch"), ("missing", 1, "invalid_input")],
)
def test_cli_exit_code_and_diff_artifact(comparison, tmp_path, mode, exit_code, status):
    """Провалить реальную CLI-проверку после искусственной подмены оценки и сохранить diff."""
    _, observations = comparison
    rows = [row.model_dump(mode="json") for row in observations]
    if mode == "mismatch":
        rows[0]["result"]["value"] = "2"
    source = tmp_path / "observations.json"
    if mode != "missing":
        source.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    report = tmp_path / "reports/diff.json"
    completed = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "scripts.check_gradebook_calculation",
            "--observations",
            str(source),
            "--report",
            str(report),
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=False,
        capture_output=True,
    )
    assert completed.returncode == exit_code, completed.stderr.decode(errors="replace")
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["status"] == status
    if mode == "mismatch":
        assert result["cases"][0]["differences"][0]["field"] == "http.result"
