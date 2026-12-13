"""Проверка переноса полей и повторного применения операций к записи НСИ."""

import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.integrations.tandem import mapping
from app.integrations.tandem.bindings import Binding, ResultPair
from app.integrations.tandem.client import BusError, BusMutation
from app.models.tandem_outbox import TandemOutbox

RESULT = "trJournalGroupEventStudentResult"


def _event(table, op, **fields):
    return TandemOutbox(source_table=table, operation=op, record_id=str(uuid4()), payload=fields)


async def _resolve(monkeypatch, event, binding, remote):
    client = AsyncMock()
    client.retrieve.return_value = remote
    monkeypatch.setattr(mapping, "get_binding", lambda *args: binding)
    session = Mock()
    session.get_bind.return_value.dialect.name = "sqlite"
    mutation = await mapping.resolve(session, event, client)
    client.retrieve.assert_awaited_once_with(binding.entity, binding.target_id)
    return mutation


@pytest.mark.parametrize(
    ("table", "column", "local", "attribute", "value", "neighbor"),
    [
        ("grade", "value", "5", "gradeAsLong", 5, {"absent": False}),
        ("attendance", "status", "absent", "absent", True, {"gradeAsLong": 5}),
    ],
)
async def test_shared_result_lifecycle(monkeypatch, table, column, local, attribute, value, neighbor):
    refs = {"eventID": str(uuid4()), "studentID": str(uuid4())}
    binding = Binding(RESULT, uuid4(), refs, {}, {column: {local: value}, "delete": {attribute: None}})
    event = _event(table, "insert", lesson_id=str(uuid4()), student_id=str(uuid4()), **{column: local})
    owned = {attribute: value}
    assert await _resolve(monkeypatch, event, binding, None) == BusMutation(
        "insert", RESULT, binding.target_id, {**refs, **owned}
    )
    existing = {**refs, **neighbor, "comment": "keep"}
    merged = {**existing, **owned}
    assert await _resolve(monkeypatch, event, binding, existing) == BusMutation(
        "update", RESULT, binding.target_id, merged
    )
    assert await _resolve(monkeypatch, event, binding, merged) is None
    event.operation = "delete"
    assert await _resolve(monkeypatch, event, binding, merged) == BusMutation(
        "update", RESULT, binding.target_id, {**existing, attribute: None}
    )
    assert await _resolve(monkeypatch, event, binding, None) is None


async def test_ambiguous_result_is_deferred(monkeypatch):
    refs = {"eventID": str(uuid4()), "studentID": str(uuid4())}
    binding = Binding(RESULT, uuid4(), refs, {}, {"value": {"5": 5}})
    event = _event("grade", "update", value="pass", lesson_id=str(uuid4()), student_id=str(uuid4()))
    with pytest.raises(BusError):
        await _resolve(monkeypatch, event, binding, refs)
    event.payload["value"] = "5"
    with pytest.raises(BusError):
        await _resolve(monkeypatch, event, binding, {**refs, "studentID": str(uuid4())})
    event.operation = "delete"
    with pytest.raises(BusError):
        await _resolve(monkeypatch, event, binding, {**refs, "gradeAsLong": 5})


@pytest.mark.parametrize(("allow_create", "explicit_record"), [(False, False), (False, True), (True, False)])
async def test_missing_result_requires_creation_permission(
    tmp_path, monkeypatch, allow_create, explicit_record
):
    """Проверить разрешение создания и удаление уже отсутствующего результата."""
    lesson, student, group_event, member, target = (uuid4() for _ in range(5))
    event = _event(
        "grade", "update", lesson_id=str(lesson), student_id=str(student), grade_type="current", value="5"
    )
    refs = {"eventID": str(group_event), "studentID": str(member)}
    endpoint = {"create": True} if allow_create else {"id": str(target)}
    rule = {
        "lesson_id": str(lesson),
        "student_id": str(student),
        "grade_type": "current",
        **refs,
        **endpoint,
    }
    grade = {
        "entity": RESULT,
        "values": {"value": {"5": 5}},
        "records": {event.record_id: {"id": str(target), "references": refs}} if explicit_record else {},
    }
    path = tmp_path / "bindings.json"
    path.write_text(json.dumps({"grade": grade, "result_pairs": [rule]}), encoding="utf-8")
    monkeypatch.setattr(settings, "tandem_bus_bindings_file", str(path))
    client = AsyncMock()
    client.retrieve.return_value = None
    session = Mock()
    session.get_bind.return_value.dialect.name = "sqlite"

    if allow_create:
        assert await mapping.resolve(session, event, client) == BusMutation(
            "insert", RESULT, ResultPair.model_validate(rule).target_id, {**refs, "gradeAsLong": 5}
        )
    else:
        with pytest.raises(BusError, match="создание не разрешено"):
            await mapping.resolve(session, event, client)

    event.operation = "delete"
    assert await mapping.resolve(session, event, client) is None


async def test_grade_comment_only_update_preserves_attendance(tmp_path, monkeypatch):
    lesson, student, group_event, member, target = (uuid4() for _ in range(5))
    refs = {"eventID": str(group_event), "studentID": str(member)}
    profile = {
        "grade": {
            "entity": RESULT,
            "fields": {"comment": "comment"},
            "values": {"value": {"5": 5}, "delete": {"gradeAsLong": None, "comment": None}},
        },
        "result_pairs": [
            {
                "lesson_id": str(lesson),
                "student_id": str(student),
                "grade_type": "current",
                **refs,
                "id": str(target),
            }
        ],
    }
    path = tmp_path / "bindings.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    monkeypatch.setattr(settings, "tandem_bus_bindings_file", str(path))
    event = _event(
        "grade",
        "update",
        lesson_id=str(lesson),
        student_id=str(student),
        grade_type="current",
        value="5",
        comment="Исправлен комментарий",
    )
    remote = {**refs, "absent": False, "gradeAsLong": 5, "comment": "Прежний комментарий"}
    client = AsyncMock()
    client.retrieve.return_value = remote
    session = Mock()
    session.get_bind.return_value.dialect.name = "sqlite"
    assert await mapping.resolve(session, event, client) == BusMutation(
        "update", RESULT, target, {**remote, "comment": event.payload["comment"]}
    )
    event.operation = "delete"
    assert await mapping.resolve(session, event, client) == BusMutation(
        "update", RESULT, target, {**remote, "gradeAsLong": None, "comment": None}
    )


async def test_explicit_lesson_fields_and_physical_delete(monkeypatch):
    entity = "trJournalGroupEvent"
    refs = {"journalGroupID": str(uuid4())}
    binding = Binding(entity, uuid4(), refs, {"date": "eventDate", "topic": "name"}, {})
    event = _event("lesson", "insert", date="2026-12-08", topic="topic", homework="local")
    assert await _resolve(monkeypatch, event, binding, None) == BusMutation(
        "insert", entity, binding.target_id, {**refs, "eventDate": "2026-12-08", "name": "topic"}
    )
    event.operation = "delete"
    assert await _resolve(monkeypatch, event, binding, refs) == BusMutation(
        "delete", entity, binding.target_id, {}
    )
    assert await _resolve(monkeypatch, event, binding, None) is None


async def test_statement_preserves_external_identity_and_never_creates_master(monkeypatch):
    """Отложить неизвестную привязку и не создавать ведомость при отсутствии мастера."""
    guid = uuid4()
    event = _event("statement", "update", source_guid=str(guid), number="42")
    binding = Binding("externalStatement", guid, {}, {"number": "number"}, {})
    with pytest.raises(BusError, match="локальное создание не разрешено"):
        await _resolve(monkeypatch, event, binding, None)
    event.payload["source_guid"] = str(uuid4())
    with pytest.raises(BusError, match="внешней идентичностью"):
        await _resolve(monkeypatch, event, binding, None)
