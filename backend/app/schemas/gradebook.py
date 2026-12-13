"""Контракт личной зачётки и итогов аттестации."""

from datetime import date as Date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.program_progress import ProgramProgressStatus


class GradebookSemester(BaseModel):
    """Учебный семестр зачётки."""

    semester: int
    course: int | None


class GradebookHeader(BaseModel):
    """Доступные реквизиты зачётной книжки студента."""

    student_id: UUID
    book_number: str | None


class GradebookSemesterList(GradebookHeader):
    """Список доступных семестров студента."""

    semesters: list[GradebookSemester]


class GradebookResult(BaseModel):
    """Опубликованный итог из закрытой ведомости."""

    value: str
    positive: bool | None
    date: Date | None


class GradebookPublicationState(StrEnum):
    """Доступность итога аттестации."""

    PENDING = "pending"
    CORRECTING = "correcting"
    PUBLISHED = "published"


class GradebookAssessment(BaseModel):
    """Отдельная аттестация по дисциплине."""

    id: UUID
    discipline_id: str
    discipline_name: str
    control_form: str | None
    hours: Decimal | None
    credits: Decimal | None
    teachers: list[str]
    publication_state: GradebookPublicationState
    status_label: str | None
    result: GradebookResult | None


class GradebookSemesterDetail(GradebookHeader, GradebookSemester):
    """Доступные аттестации за один семестр."""

    assessments: list[GradebookAssessment]


class GradebookDisciplineDetail(GradebookSemesterDetail):
    """Доступные аттестации по одной дисциплине семестра."""

    discipline_id: str


class GradebookProgramProgress(BaseModel):
    """Готовый процент по полному назначенному плану."""

    percent: Annotated[float, Field(ge=0, le=100)] | None
    status: ProgramProgressStatus


class GradebookOfferingAssessment(BaseModel):
    """Состояние аттестации в разрешённой реализации дисциплины."""

    assessment_id: UUID
    publication_state: GradebookPublicationState
    completed: bool


class GradebookOfferingProgress(BaseModel):
    """Доступные состояния аттестаций одной реализации."""

    student_id: UUID
    offering_id: UUID
    assessments: list[GradebookOfferingAssessment]
