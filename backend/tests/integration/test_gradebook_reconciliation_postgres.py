"""Численная сверка настоящего импорта и HTTP-чтения зачётки на PostgreSQL."""

import asyncio
import json
import os
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from test_gradebook_read_postgres import _headers
from test_gradebook_read_postgres import gradebook as gradebook
from test_gradebook_storage_postgres import migrated_gradebook as migrated_gradebook

from app.models.gradebook import GradebookEntry
from app.repositories.gradebook_repository import GradebookRepository
from scripts.check_gradebook_calculation import FIXTURES, CalculationFixtures, Observation, reconcile

pytestmark = pytest.mark.integration


def _write_observations(path, observations):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps([row.model_dump(mode="json") for row in observations], ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )


async def test_imported_final_results_match_shared_calculation(client, gradebook):
    """Сверить фиксированные итоги через импорт, SQL и публичный API без подмены расчётом."""
    fixtures = CalculationFixtures.model_validate_json(FIXTURES.read_text(encoding="utf-8"))
    observations = []
    async with gradebook.sessions.begin() as session:
        repository = GradebookRepository(session)
        for case in fixtures.cases:
            source = case.source_result
            await repository.import_projection(
                GradebookEntry(
                    **{**gradebook.entry_fields, "discipline_id": case.id},
                    external_id=case.id,
                    offering_id=gradebook.offering,
                    publication_state=case.publication_state.value,
                    result_value=source.value if source else None,
                    result_positive=source.positive if source else None,
                    result_date=source.date if source else None,
                    source_result_id=f"result-{case.id}" if source else None,
                    source_statement_id=str(uuid4()),
                    source_statement_closed_at=gradebook.now if source else None,
                )
            )
    for case in fixtures.cases:
        response = await client.get(f"{gradebook.root}/1/disciplines/{case.id}", headers=_headers("student"))
        assert response.status_code == 200
        [assessment] = response.json()["assessments"]
        observations.append(
            Observation(
                id=case.id,
                publication_state=assessment["publication_state"],
                status_label=assessment["status_label"],
                result=assessment["result"],
            )
        )
    report = reconcile(fixtures, observations)
    # Снимок для CI содержит только синтетические идентификаторы случаев и поля результата.
    if path := os.getenv("LKS_GRADEBOOK_RECONCILIATION_OBSERVATIONS"):
        await asyncio.to_thread(_write_observations, path, observations)
    assert report.status == "matched", report.model_dump_json(indent=2)


async def test_source_disagreement_is_reported_without_replacing_grade(client, gradebook):
    """Сохранить итог источника при расхождении и выявить его независимой сверкой."""
    fixtures = CalculationFixtures.model_validate_json(FIXTURES.read_text(encoding="utf-8"))
    case = fixtures.cases[0]
    async with gradebook.sessions.begin() as session:
        await GradebookRepository(session).import_projection(
            GradebookEntry(
                **{**gradebook.entry_fields, "discipline_id": case.id},
                external_id=case.id,
                offering_id=gradebook.offering,
                publication_state="published",
                result_value="2",
                result_positive=False,
                result_date=date(2026, 12, 12),
                source_result_id="disagreeing-result",
                source_statement_id=str(uuid4()),
                source_statement_closed_at=gradebook.now,
            )
        )
    response = await client.get(f"{gradebook.root}/1/disciplines/{case.id}", headers=_headers("student"))
    assert response.status_code == 200
    [assessment] = response.json()["assessments"]
    assert assessment["result"]["value"] == "2"
    observations = [
        Observation(
            id=row.id,
            publication_state=row.publication_state,
            status_label="На исправлении" if row.publication_state.value == "correcting" else None,
            result=row.source_result,
        )
        for row in fixtures.cases
    ]
    observations[0] = Observation(
        id=case.id,
        publication_state=assessment["publication_state"],
        status_label=assessment["status_label"],
        result=assessment["result"],
    )
    report = reconcile(fixtures, observations)
    assert report.status == "mismatch"
    assert any(diff.field == "http.result" for diff in report.cases[0].differences)
    assert not report.differences
    assert not any(row.differences for row in report.cases[1:])
