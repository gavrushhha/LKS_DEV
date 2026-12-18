"""Сборка роутеров версии v1."""

from fastapi import APIRouter

from app.api.v1 import (
    attendance_basis,
    dictionaries,
    gradebook,
    grading_management,
    grading_scales,
    journal,
    schedule,
    sick_leaves,
    statements,
    student_requests,
    theses,
)

api_router = APIRouter()
api_router.include_router(schedule.router)
api_router.include_router(schedule.source_status_router)
api_router.include_router(journal.router)
api_router.include_router(gradebook.router)
api_router.include_router(attendance_basis.router)
api_router.include_router(statements.router)
api_router.include_router(theses.router)
api_router.include_router(sick_leaves.router)
api_router.include_router(dictionaries.router)
api_router.include_router(grading_scales.router)
api_router.include_router(grading_management.router)
api_router.include_router(student_requests.router)
