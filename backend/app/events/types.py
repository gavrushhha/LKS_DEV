"""Реестр типов событий (ТЗ, 8.2)."""

THESIS_SUBMITTED = "thesis.submitted"
THESIS_REVIEWED = "thesis.reviewed"
THESIS_ADMITTED = "thesis.admitted"
SICK_LEAVE_SUBMITTED = "sick_leave.submitted"
NOTIFICATION_REQUESTED = "notification.requested"

LESSON_CREATED = "lesson.created"
GRADE_CREATED = "grade.created"
GRADE_UPDATED = "grade.updated"
GRADEBOOK_UPDATED = "gradebook.updated"
GRADING_SCHEME_APPLIED = "grading_scheme.applied"
ATTENDANCE_MARKED = "attendance.marked"
STATEMENT_FORMED = "statement.formed"
STATEMENT_CLOSED = "statement.closed"
SCHEDULE_SYNC_COMPLETED = "schedule.sync.completed"
SCHEDULE_SOURCE_DEGRADED = "schedule.source.degraded"
REQUEST_SUBMITTED = "request.submitted"
REQUEST_STATUS_CHANGED = "request.status_changed"

ALL_EVENTS = (
    NOTIFICATION_REQUESTED,
    SICK_LEAVE_SUBMITTED,
    THESIS_SUBMITTED,
    THESIS_REVIEWED,
    THESIS_ADMITTED,
    LESSON_CREATED,
    GRADE_CREATED,
    GRADE_UPDATED,
    GRADEBOOK_UPDATED,
    GRADING_SCHEME_APPLIED,
    ATTENDANCE_MARKED,
    STATEMENT_FORMED,
    STATEMENT_CLOSED,
    SCHEDULE_SYNC_COMPLETED,
    SCHEDULE_SOURCE_DEGRADED,
    REQUEST_SUBMITTED,
    REQUEST_STATUS_CHANGED,
)
