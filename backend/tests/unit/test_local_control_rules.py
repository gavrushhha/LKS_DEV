"""Совместимость прежних отпечатков и изоляция локальных контрольных элементов."""

import json
from hashlib import sha256
from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_brs_calculation import rules

from app.domain.brs import ALGORITHM_VERSION, GradingRules, LocalControlElement, RuleEvent, active_events
from app.repositories.grading_rules import rule_revision


def test_empty_extensions_keep_existing_rule_hash():
    """Не требовать переимпорта существующих правил только из-за новых пустых полей."""
    config = rules()
    original = config.model_dump(
        mode="json", exclude={"local_controls", "archived_controls", "control_labels"}
    )
    expected = sha256(
        json.dumps(
            {"algorithm": ALGORITHM_VERSION, "rules": original},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    assert rule_revision(config) == expected


def test_archived_source_and_local_elements_leave_calculation_only():
    """Сохранить сведения об архивной колонке без её участия в новой формуле."""
    source = RuleEvent(
        lesson_id=uuid4(),
        source_event_id="1",
        source_event_guid=uuid4(),
        module_id="m",
        kind="action",
        weight=50,
    )
    local = LocalControlElement(id=uuid4(), lesson_id=uuid4(), name="Контрольная", module_id="m", weight=50)
    config = rules().model_copy(
        update={
            "events": (source,),
            "local_controls": (local,),
            "archived_controls": (source.source_event_guid,),
        }
    )
    (event,) = active_events(config)
    assert event.event_id == f"local:{local.id}" and event.lesson_id == local.lesson_id
    assert config.events[0] == source
    assert rule_revision(config) != rule_revision(rules())


def test_local_element_cannot_reuse_existing_lesson():
    """Не смешивать две работы и их оценки в одной колонке журнала."""
    lesson = uuid4()
    config = rules().model_copy(
        update={
            "events": (
                RuleEvent(
                    lesson_id=lesson,
                    source_event_id="1",
                    source_event_guid=uuid4(),
                    module_id="m",
                    kind="action",
                    weight=50,
                ),
            ),
            "local_controls": (
                LocalControlElement(id=uuid4(), lesson_id=lesson, name="Дубль", module_id="m"),
            ),
        }
    )
    with pytest.raises(ValidationError):
        GradingRules.model_validate(config.model_dump())
