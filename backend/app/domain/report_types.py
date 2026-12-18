"""Поддерживаемые виды и форматы отчётов."""

from enum import StrEnum


class ReportType(StrEnum):
    """Виды отчётов по учебной деятельности."""

    GRADES = "grades"
    ATTENDANCE = "attendance"
    WORKLOAD = "workload"


class ReportFormat(StrEnum):
    """Форматы файлов отчётов."""

    XLSX = "xlsx"
    PDF = "pdf"


REPORT_NAMES: dict[ReportType, str] = {
    ReportType.GRADES: "Успеваемость",
    ReportType.ATTENDANCE: "Посещаемость",
    ReportType.WORKLOAD: "Учебная нагрузка",
}
