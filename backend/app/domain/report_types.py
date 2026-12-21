"""Поддерживаемые виды и форматы отчётов."""

from enum import StrEnum
from typing import Literal

ReportJobStatus = Literal["queued", "running", "done", "failed"]


class ReportType(StrEnum):
    """Виды отчётов по учебной деятельности."""

    GRADES = "grades"
    ATTENDANCE = "attendance"
    WORKLOAD = "workload"


class ReportFormat(StrEnum):
    """Форматы файлов отчётов."""

    XLSX = "xlsx"
    PDF = "pdf"

    @property
    def media_type(self) -> str:
        """Получить тип содержимого файла."""
        if self is ReportFormat.PDF:
            return "application/pdf"
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


REPORT_NAMES: dict[ReportType, str] = {
    ReportType.GRADES: "Успеваемость",
    ReportType.ATTENDANCE: "Посещаемость",
    ReportType.WORKLOAD: "Учебная нагрузка",
}
