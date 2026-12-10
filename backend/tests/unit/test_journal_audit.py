"""Сериализация независимых и полных снимков состояния журнала."""

import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from app.models.journal import Attendance, Grade, Lesson
from app.repositories.journal_audit import snapshot_attendance, snapshot_grade, snapshot_lesson


def test_grade_snapshot_preserves_precision_context_and_old_state():
    """Сохранить точный вес, UTC-время и прежнее значение после изменения ORM-объекта."""
    local = datetime(2026, 12, 8, 14, tzinfo=timezone(timedelta(hours=3)))
    grade = Grade(
        id=uuid4(),
        offering_id=uuid4(),
        lesson_id=None,
        student_id=uuid4(),
        value="4",
        grade_type="current",
        weight=Decimal("1.25"),
        comment=None,
        created_by=uuid4(),
        created_at=local,
        updated_at=local,
    )
    before = snapshot_grade(grade, group_id="101")
    grade.value, grade.weight = "5", Decimal("2.50")
    after = snapshot_grade(grade, group_id="101")
    assert before["value"] == "4" and before["weight"] == "1.25"
    assert after["value"] == "5" and after["weight"] == "2.50"
    assert before["created_at"] == local.astimezone(UTC).isoformat()
    assert before["lesson_id"] is None and before["deleted_at"] is None
    assert json.loads(json.dumps(before))["offering_id"] == str(grade.offering_id)


def test_lesson_snapshot_keeps_unchanged_fields_and_group():
    """Сохранить домашнее задание и дату вместе с изменяемой темой занятия."""
    lesson = Lesson(
        id=uuid4(),
        offering_id=uuid4(),
        date=date(2026, 12, 8),
        pair_number=2,
        lesson_type="lab",
        topic="Тема",
        homework="Задание",
        extra=True,
    )
    before = snapshot_lesson(lesson, group_id="101")
    lesson.topic = "Новая тема"
    assert before["topic"] == "Тема" and before["homework"] == "Задание"
    assert before["date"] == "2026-12-08" and before["group_id"] == "101"
    json.dumps(before)


def test_attendance_snapshot_keeps_linkage_and_soft_delete():
    """Сохранить связь отметки со студентом и занятием вместе с моментом удаления."""
    mark = Attendance(
        id=uuid4(),
        lesson_id=uuid4(),
        student_id=uuid4(),
        status="late",
        deleted_at=datetime(2026, 12, 8, 12, tzinfo=UTC),
    )
    before = snapshot_attendance(mark, offering_id=str(uuid4()), group_id="101")
    mark.status = "excused"
    assert before["status"] == "late" and before["student_id"] == str(mark.student_id)
    assert before["lesson_id"] == str(mark.lesson_id) and before["deleted_at"] is not None
    json.dumps(before)
