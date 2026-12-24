"""Сборка роутеров версии v1."""

from fastapi import APIRouter

from app.api.v1 import (
    attendance_basis,
    courses,
    curriculum,
    dictionaries,
    doc_sed,
    doc_tasks,
    doc_workflow,
    gradebook,
    grading_management,
    grading_scales,
    journal,
    reports,
    schedule,
    sick_leaves,
    statements,
    student_requests,
    teacher_docs,
    theses,
    trajectories,
    workload,
)

api_router = APIRouter()
api_router.include_router(schedule.router)
api_router.include_router(schedule.source_status_router)
api_router.include_router(journal.router)
api_router.include_router(courses.router)
api_router.include_router(reports.router)
api_router.include_router(workload.router)
api_router.include_router(gradebook.router)
api_router.include_router(attendance_basis.router)
api_router.include_router(statements.router)
api_router.include_router(theses.router)
api_router.include_router(sick_leaves.router)
api_router.include_router(curriculum.router)
api_router.include_router(trajectories.router)
# Статический путь tasks должен распознаваться до параметра UUID карточки.
api_router.include_router(doc_tasks.router)
api_router.include_router(teacher_docs.router)
api_router.include_router(doc_workflow.router)
api_router.include_router(doc_sed.router)
api_router.include_router(dictionaries.router)
api_router.include_router(grading_scales.router)
api_router.include_router(grading_management.router)
api_router.include_router(student_requests.router)
