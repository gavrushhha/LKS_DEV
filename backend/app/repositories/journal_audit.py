"""JSON-снимки состояния изменяемых сущностей журнала."""

from datetime import UTC, datetime

from app.models.journal import Attendance, Grade, Lesson


def _timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def snapshot_grade(grade: Grade, *, group_id: str) -> dict[str, object]:
    """Сохранить полное состояние оценки без изменяемых ссылок на ORM-объект."""
    return {
        "id": str(grade.id),
        "offering_id": str(grade.offering_id),
        "group_id": group_id,
        "lesson_id": str(grade.lesson_id) if grade.lesson_id is not None else None,
        "student_id": str(grade.student_id),
        "value": grade.value,
        "grade_type": grade.grade_type,
        "weight": str(grade.weight),
        "comment": grade.comment,
        "created_by": str(grade.created_by) if grade.created_by is not None else None,
        "created_at": _timestamp(grade.created_at),
        "updated_at": _timestamp(grade.updated_at),
        "deleted_at": _timestamp(grade.deleted_at),
    }


def snapshot_lesson(lesson: Lesson, *, group_id: str) -> dict[str, object]:
    """Сохранить состояние занятия с неизменяемым контекстом дисциплины и группы."""
    return {
        "id": str(lesson.id),
        "offering_id": str(lesson.offering_id),
        "group_id": group_id,
        "schedule_entry_external_id": lesson.schedule_entry_external_id,
        "date": lesson.date.isoformat(),
        "pair_number": lesson.pair_number,
        "lesson_type": lesson.lesson_type,
        "topic": lesson.topic,
        "homework": lesson.homework,
        "extra": lesson.extra,
    }


def snapshot_attendance(mark: Attendance, *, offering_id: str, group_id: str) -> dict[str, object]:
    """Сохранить отметку студента и принадлежность занятия дисциплине и группе."""
    return {
        "id": str(mark.id),
        "offering_id": offering_id,
        "group_id": group_id,
        "lesson_id": str(mark.lesson_id),
        "student_id": str(mark.student_id),
        "status": mark.status,
        "absence_valid": bool(mark.absence_valid),
        "deleted_at": _timestamp(mark.deleted_at),
    }
