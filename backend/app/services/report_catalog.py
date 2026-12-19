"""Сборка каталога поддерживаемых видов отчётов."""

from functools import lru_cache
from importlib.resources import files

from app.domain.report_types import REPORT_NAMES, ReportFormat, ReportType
from app.schemas.reports import ReportParameters, ReportTemplate, ReportTypeInfo


@lru_cache(maxsize=len(ReportType))
def get_report_template(report_type: ReportType) -> ReportTemplate:
    """Загрузить и проверить локальный шаблон выбранного вида отчёта."""
    raw = files("app.report_templates").joinpath(f"{report_type.value}.json").read_text(encoding="utf-8")
    template = ReportTemplate.model_validate_json(raw)
    if template.type != report_type:
        raise ValueError("Вид отчёта в шаблоне не совпадает с выбранным")
    return template


def get_template_file(report_type: ReportType, report_format: ReportFormat) -> bytes:
    """Получить файл шаблона заданного вида и формата из пакета."""
    return files("app.report_templates").joinpath(f"{report_type.value}.{report_format.value}").read_bytes()


def list_report_types() -> list[ReportTypeInfo]:
    """Получить виды отчётов, форматы и общую схему параметров."""
    return [
        ReportTypeInfo(
            type=report_type,
            name=REPORT_NAMES[report_type],
            formats=list(ReportFormat),
            parameters_schema=ReportParameters.model_json_schema(by_alias=True),
            template_version=get_report_template(report_type).version,
        )
        for report_type in (ReportType.GRADES, ReportType.ATTENDANCE)
    ]
