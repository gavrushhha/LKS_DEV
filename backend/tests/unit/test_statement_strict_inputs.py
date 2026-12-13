"""Строгие входы JSON-карт и HTTP-версий электронной ведомости."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.statement_deps import get_statement_service
from app.integrations.strict_json import load_unique_json
from app.main import app
from app.schemas.statements import StatementImport, StatementMutation
from app.services.statement_rating import RatingSlotBinding, StatementRatingBinding
from app.source.tandem.statement_reader import StatementBinding


def source_binding():
    """Построить синтетическую корректную карту с документированными делителями."""
    return {
        "source_journal_guid": str(uuid4()),
        "source_period_guid": str(uuid4()),
        "source_slots": {},
        "offering_id": str(uuid4()),
        "period_id": str(uuid4()),
        "version": 1,
        "kind": "regular",
        "discriminator": 664,
        "discipline": "Алгебра",
        "period": "Осень",
        "student_ids": {"1": str(uuid4())},
        "student_groups": {"1": "2"},
        "source_utc_offset_minutes": 0,
        "mark_values": {},
        "rating_part_number": 0,
        "rating_divisor": "1000",
        "total_divisor": "0.5",
    }


@pytest.mark.parametrize(
    "raw",
    [
        '{"g":{},"g":{}}',
        '{"g":{"slots":{"1":{},"1":{}}}}',
        '{"g":{"student_groups":{"1":"A","1":"B"}}}',
        '{"g":{"final_points":0,"final_points":1}}',
        '{"g":NaN}',
    ],
)
def test_raw_maps_reject_duplicates_at_every_depth(raw):
    with pytest.raises(ValueError):
        load_unique_json(raw)


@pytest.mark.parametrize(
    "field", ["version", "discriminator", "rating_part_number", "source_utc_offset_minutes"]
)
@pytest.mark.parametrize("value", [True, False, "1", 1.5, None])
def test_source_map_integer_types_are_strict(field, value):
    binding = source_binding()
    binding[field] = value
    with pytest.raises(ValidationError):
        StatementBinding.model_validate(load_unique_json(json.dumps(binding)))


@pytest.mark.parametrize("value", [True, False, "1", [], {}, float("inf"), float("nan")])
def test_rating_points_reject_non_json_numbers(value):
    with pytest.raises(ValidationError):
        RatingSlotBinding(
            student_id=uuid4(), group_id="1", source_wpe_id="2", source_wpe_guid=uuid4(), final_points=value
        )


@pytest.mark.parametrize("value", [0, 0.0, 1, 0.125, None])
def test_rating_points_preserve_zero_fraction_and_null(value):
    slot = RatingSlotBinding(
        student_id=uuid4(), group_id="1", source_wpe_id="2", source_wpe_guid=uuid4(), final_points=value
    )
    assert slot.final_points == value


@pytest.mark.parametrize(
    "value", [True, False, None, "NaN", "Infinity", "1e3", " 1", "1,5", "0", 0, -1, [], {}]
)
def test_divisors_reject_ambiguous_or_nonpositive_values(value):
    binding = source_binding()
    binding["rating_divisor"] = value
    with pytest.raises(ValidationError):
        StatementBinding.model_validate(binding)


@pytest.mark.parametrize("value", ["1000", "0.125", 1000, 0.125])
def test_divisors_accept_documented_numbers(value):
    binding = source_binding()
    binding["rating_divisor"] = value
    assert StatementBinding.model_validate(binding).rating_divisor > 0


@pytest.mark.parametrize("revision", [True, False, "1", 0, -1, 1.5, None, 2147483648, 10**100])
@pytest.mark.parametrize("method", ["post", "patch"])
async def test_invalid_revision_is_rejected_before_service(client, monkeypatch, revision, method):
    service = SimpleNamespace(prepare=AsyncMock(), mutate=AsyncMock())
    monkeypatch.setitem(app.dependency_overrides, get_statement_service, lambda: service)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "test", ("admin",))
    )
    path = "/api/v1/statements" + ("/" + str(uuid4()) if method == "patch" else "")
    body = {"revision": revision} | ({"source_guid": str(uuid4())} if method == "post" else {})
    response = await getattr(client, method)(path, json=body, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 400 and response.json()["code"] == "validation_error"
    assert response.headers["content-type"].startswith("application/problem+json")
    service.prepare.assert_not_awaited()
    service.mutate.assert_not_awaited()


@pytest.mark.parametrize("method", ["post", "patch"])
async def test_valid_revision_and_string_uuid_reach_service(client, monkeypatch, method):
    service = SimpleNamespace(
        prepare=AsyncMock(side_effect=ApiError(409, "statement_revision_conflict", "Версия изменилась")),
        mutate=AsyncMock(side_effect=ApiError(409, "statement_revision_conflict", "Версия изменилась")),
    )
    monkeypatch.setitem(app.dependency_overrides, get_statement_service, lambda: service)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(uuid4()), "test", ("admin",))
    )
    guid = uuid4()
    body = {"revision": 2} | ({"source_guid": str(guid)} if method == "post" else {})
    response = await getattr(client, method)(
        "/api/v1/statements" + ("/" + str(guid) if method == "patch" else ""),
        json=body,
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 409 and response.json()["code"] == "statement_revision_conflict"
    call = service.prepare if method == "post" else service.mutate
    call.assert_awaited_once()
    if method == "post":
        assert isinstance(call.call_args.args[1].source_guid, UUID)


def test_valid_integer_dto_and_rating_version():
    assert StatementImport(source_guid=str(uuid4()), revision=1).revision == 1
    assert StatementMutation(revision=1).revision == 1
    for bad in [True, False, "1", 1.5, None]:
        with pytest.raises(ValidationError):
            StatementRatingBinding(
                source_statement_guid=uuid4(),
                statement_version=bad,
                offering_id=uuid4(),
                period_id=uuid4(),
                source_journal_guid=uuid4(),
                source_period_guid=uuid4(),
                rule_revision="a" * 64,
                slots={},
            )


@pytest.mark.parametrize("version", [1, 2147483647, 0, -1, 2147483648, True, False, "1", 1.0, None])
def test_master_version_has_one_strict_integer_contract(version):
    from app.schemas.statements import SourceStatement, StatementListItem, StatementRevisionRequest

    guid = uuid4()
    source = {
        "source_guid": guid,
        "offering_id": uuid4(),
        "period_id": uuid4(),
        "kind": "regular",
        "source_status": "draft",
        "discipline": "Алгебра",
        "period": "Осень",
        "rows": [],
    }
    cases = [
        (SourceStatement, source | {"version": version}),
        (StatementImport, {"source_guid": guid, "revision": version}),
        (StatementMutation, {"revision": version}),
        (
            StatementRevisionRequest,
            {"revision": version, "workflow_revision": 1, "reason": "Исправление результатов"},
        ),
        (StatementListItem, source | {"id": uuid4(), "version": version, "number": None}),
        (StatementBinding, source_binding() | {"version": version}),
        (
            StatementRatingBinding,
            {
                "source_statement_guid": guid,
                "statement_version": version,
                "offering_id": uuid4(),
                "period_id": uuid4(),
                "source_journal_guid": uuid4(),
                "source_period_guid": uuid4(),
                "rule_revision": "a" * 64,
                "slots": {},
            },
        ),
    ]
    for model, body in cases:
        if type(version) is int and 1 <= version <= 2147483647:
            model.model_validate(body)
        else:
            with pytest.raises(ValidationError):
                model.model_validate(body)
    assert StatementMutation(revision=1, workflow_revision=2147483648).workflow_revision == 2147483648
