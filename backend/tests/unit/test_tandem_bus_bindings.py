"""Профили НСИ и идентификация новых локальных записей."""

import json
from uuid import uuid4

import pytest

from app.core.config import settings
from app.integrations.tandem.bindings import RESULT, get_binding, load_bindings
from app.integrations.tandem.client import BusError


def configure(tmp_path, monkeypatch, data):
    path = tmp_path / "bindings.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(settings, "tandem_bus_bindings_file", str(path))
    return load_bindings(path)


def test_new_grade_and_attendance_share_one_guid_without_row_bindings(tmp_path, monkeypatch):
    lesson, student, event, member = (str(uuid4()) for _ in range(4))
    configure(
        tmp_path,
        monkeypatch,
        {
            "grade": {"entity": RESULT, "values": {"value": {"5": 5}}},
            "attendance": {"entity": RESULT, "values": {"status": {"absent": True}}},
            "result_pairs": [
                {
                    "lesson_id": lesson,
                    "student_id": student,
                    "eventID": event,
                    "studentID": member,
                    "grade_type": "current",
                    "create": True,
                }
            ],
        },
    )
    payload = {"lesson_id": lesson, "student_id": student, "grade_type": "current"}
    grade = get_binding("grade", str(uuid4()), payload)
    assert grade.target_id == get_binding("attendance", str(uuid4()), payload).target_id
    assert grade.references == {"eventID": event, "studentID": member}
    with pytest.raises(BusError):
        get_binding("grade", str(uuid4()), {**payload, "grade_type": "other"})
    with pytest.raises(BusError):
        get_binding("grade", str(uuid4()), {**payload, "student_id": str(uuid4())})


def test_owned_lesson_resolves_parent_through_typed_foreign_key(tmp_path, monkeypatch):
    offering, remote_group, lesson = (uuid4() for _ in range(3))
    configure(
        tmp_path,
        monkeypatch,
        {
            "offering": {
                "entity": "trJournalGroup",
                "records": {
                    str(offering): {"id": str(remote_group), "references": {"journalID": str(uuid4())}}
                },
            },
            "lesson": {
                "entity": "trJournalGroupEvent",
                "use_local_id": True,
                "fields": {"topic": "name"},
                "references_from": {"offering_id": "journalGroupID"},
            },
        },
    )
    binding = get_binding("lesson", str(lesson), {"offering_id": str(offering)})
    assert binding.target_id == lesson and binding.references == {"journalGroupID": str(remote_group)}
    with pytest.raises(BusError):
        get_binding("lesson", str(lesson), {"offering_id": str(uuid4())})


@pytest.mark.parametrize(
    "data",
    [
        {"grade": {"entity": RESULT, "values": {"value": {"5": True}}}},
        {"schedule_group": {"entity": "academicGroup", "use_local_id": True}},
        {"lesson": {"entity": "address", "fields": {"topic": "name"}}},
        {"lesson": {"entity": "trJournalGroupEvent", "fields": {"topic": "dataOwner"}}},
        {"lesson": {"entity": "trJournalGroupEvent", "records": {"bogus": {"id": "bad"}}}},
        {"audit_record": {"entity": "academicGroup"}},
        {"lesson": {"entity": "trJournalGroupEvent", "fields": {"missing_column": "name"}}},
    ],
)
def test_invalid_profile_is_rejected(tmp_path, monkeypatch, data):
    with pytest.raises(BusError):
        configure(tmp_path, monkeypatch, data)


def test_duplicate_json_key_is_rejected(tmp_path):
    path = tmp_path / "bindings.json"
    path.write_text('{"lesson": {}, "lesson": {}}', encoding="utf-8")
    with pytest.raises(BusError, match="Повторяющийся"):
        load_bindings(path)
