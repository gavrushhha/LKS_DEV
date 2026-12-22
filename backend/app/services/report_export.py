"""Формирование файлов отчётов из подготовленных строк."""

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from openpyxl import load_workbook  # type: ignore[import-untyped]
from reportlab.lib import colors  # type: ignore[import-untyped]
from reportlab.lib.styles import ParagraphStyle  # type: ignore[import-untyped]
from reportlab.pdfbase import pdfmetrics  # type: ignore[import-untyped]
from reportlab.pdfbase.ttfonts import TTFont  # type: ignore[import-untyped]
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle  # type: ignore[import-untyped]

from app.core.config import settings
from app.core.errors import ApiError
from app.domain.report_types import ReportFormat, ReportType
from app.services.report_catalog import get_report_template, get_template_file

_FIELDS = {
    ReportType.GRADES: ("student", "avg", "brs_points"),
    ReportType.ATTENDANCE: ("student", "absences", "lates"),
    ReportType.WORKLOAD: ("planned_hours", "actual_hours"),
}
_HEADERS = {
    ReportType.GRADES: ("Студент", "Средний балл", "Баллы БРС"),
    ReportType.ATTENDANCE: ("Студент", "Пропуски", "Опоздания"),
    ReportType.WORKLOAD: ("План, ч", "Факт, ч"),
}


def render_report(
    report_type: ReportType, report_format: ReportFormat, rows: list[dict[str, object]]
) -> bytes:
    """Сформировать отчёт без преобразования расчётных показателей."""
    fields = _FIELDS.get(report_type)
    if fields is None:
        raise ApiError(503, "report_template_unavailable", "Макет отчёта не согласован")
    output = BytesIO()
    template = get_report_template(report_type)
    if report_format == ReportFormat.XLSX:
        workbook = load_workbook(BytesIO(get_template_file(report_type, report_format)))
        sheet = workbook.active
        for row in rows:
            sheet.append([row.get(field) for field in fields])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        workbook.save(output)
        return output.getvalue()

    font = next(
        (
            p
            for p in (
                Path(settings.statement_pdf_font_path)
                if settings.statement_pdf_font_path
                else Path("/missing"),
                Path("C:/Windows/Fonts/arial.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            )
            if p.is_file()
        ),
        None,
    )
    if font is None:
        raise ApiError(503, "report_font_unavailable", "Шрифт кириллицы для PDF не настроен")
    if "ReportUnicode" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("ReportUnicode", str(font)))
    style = ParagraphStyle("report", fontName="ReportUnicode", fontSize=9, leading=12)
    values = [_HEADERS[report_type]] + [tuple(row.get(field) for field in fields) for row in rows]
    table = Table(
        [
            [Paragraph(escape(str(value)) if value is not None else "—", style) for value in line]
            for line in values
        ],
        repeatRows=1,
        colWidths=[240, 240] if report_type == ReportType.WORKLOAD else [220, 130, 130],
    )
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.grey)]))
    SimpleDocTemplate(output).build([Paragraph(escape(template.title), style), table])
    return output.getvalue()
