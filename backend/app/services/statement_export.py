"""Технические шаблоны PDF и XLSX по сохранённым данным ведомости."""

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from openpyxl import Workbook  # type: ignore[import-untyped]
from reportlab.lib import colors  # type: ignore[import-untyped]
from reportlab.lib.pagesizes import A4, landscape  # type: ignore[import-untyped]
from reportlab.lib.styles import ParagraphStyle  # type: ignore[import-untyped]
from reportlab.pdfbase import pdfmetrics  # type: ignore[import-untyped]
from reportlab.pdfbase.ttfonts import TTFont  # type: ignore[import-untyped]
from reportlab.platypus import (  # type: ignore[import-untyped]
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.core.config import settings
from app.core.errors import ApiError
from app.domain.statement_workflow import statement_state
from app.schemas.statements import RATING_KINDS, StatementResponse

PDF_MEDIA = "application/pdf"
XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


KINDS = {
    "regular": "Обычная ведомость",
    "individual": "Индивидуальная ведомость",
    "exam_sheet": "Экзаменационный лист",
    "retake_1": "Ведомость ППА 1",
    "retake_2": "Ведомость ППА 2",
    "academic_difference": "Лист академической разницы",
}


def _cells(snapshot: StatementResponse) -> list[list[str]]:
    rating = snapshot.kind in RATING_KINDS
    result = [
        ["Студент", "Группа"]
        + (["Текущий рейтинг"] if rating else [])
        + ["Баллы контроля", "Итоговый ЭК", "Итого", "Допуск"]
    ]
    for row in snapshot.rows:
        result.append(
            [row.student_name, row.group_id]
            + ([row.current_rating if row.current_rating is not None else "—"] if rating else [])
            + [
                str(row.final_points) if row.final_points is not None else "—",
                row.final_mark or "—",
                row.total if row.total is not None else "—",
                "—" if row.admitted is None else ("Да" if row.admitted else "Нет"),
            ]
        )
    return result


def _caption(snapshot: StatementResponse) -> list[str]:
    stage = statement_state(
        snapshot.source_status,
        workflow_state=snapshot.workflow_state,
        fixed_at=snapshot.fixed_at,
        signed_at=snapshot.signed_at,
        signature_stub=snapshot.signature_stub,
        closed_at=snapshot.closed_at,
    )
    fixation = (
        snapshot.fixed_at.isoformat()
        if snapshot.fixed_at
        else (
            "зафиксирована, дата отсутствует в снимке"
            if stage in {"formed", "signed", "closed"}
            else "не зафиксирована"
        )
    )
    closure = (
        snapshot.closed_at.isoformat()
        if snapshot.closed_at
        else ("закрыта, дата отсутствует в снимке" if stage == "closed" else "не закрыта")
    )
    signature = "Подпись: нет сведений в снимке"
    if snapshot.source_signature_confirmed:
        signature = "Подпись: подтверждены данные источника; дата и подписант не прочитаны"
    if snapshot.signed_at or snapshot.signed_by or snapshot.signature_stub:
        signed_date = snapshot.signed_at.isoformat() if snapshot.signed_at else "дата отсутствует в снимке"
        signature = (
            f"Подпись: {signed_date}; "
            f"stub: {'да' if snapshot.signature_stub else 'нет'}; "
            f"подписант: {snapshot.signed_by or 'не указан в снимке'}"
        )
    return [
        f"Ведомость {snapshot.number or snapshot.source_guid}",
        f"Дисциплина: {snapshot.discipline}",
        f"Период: {snapshot.period}",
        f"Вид: {KINDS[snapshot.kind]}; версия: {snapshot.version}; редакция: {snapshot.workflow_revision}; "
        f"стадия: {stage}; статус источника: {snapshot.source_status}",
        f"Фиксация: {fixation}",
        signature,
        f"Закрытие: {closure}",
        f"Бланк ЛКС {snapshot.template_id}; {KINDS[snapshot.kind]}. "
        + (
            "Рейтинг учтён в сохранённом снимке."
            if snapshot.kind in RATING_KINDS
            else "Текущий рейтинг не учитывается."
        ),
    ]


def render_statement(snapshot: StatementResponse, extension: str) -> tuple[bytes, str]:
    """Сформировать бинарный документ без изменения данных и стадии ведомости."""
    if snapshot.template_id not in {"technical_v1", "lks_v1"}:
        raise ApiError(503, "statement_template_unavailable", "Шаблон ведомости не подключён")
    output = BytesIO()
    if extension == "xlsx":
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Ведомость"
        for values in [[line] for line in _caption(snapshot)] + [[]] + _cells(snapshot):
            sheet.append(values)
        # Текст из источника не должен превратиться в формулу Excel.
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        for column, width in zip("ABCDEF", (45, 25, 23, 20, 20, 15), strict=True):
            sheet.column_dimensions[column].width = width
        sheet.freeze_panes = "A11"
        workbook.save(output)
        return output.getvalue(), XLSX_MEDIA
    if extension != "pdf":
        raise ApiError(400, "invalid_export_format", "Неизвестный формат выгрузки")
    font_path = next(
        (
            path
            for path in (
                Path(settings.statement_pdf_font_path)
                if settings.statement_pdf_font_path
                else Path("/missing"),
                Path("C:/Windows/Fonts/arial.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            )
            if path.is_file()
        ),
        None,
    )
    if font_path is None:
        raise ApiError(503, "statement_font_unavailable", "Шрифт кириллицы для PDF не настроен")
    if "StatementUnicode" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("StatementUnicode", str(font_path)))
    style = ParagraphStyle("statement", fontName="StatementUnicode", fontSize=9, leading=12)
    elements = [Paragraph(escape(line), style) for line in _caption(snapshot)]
    elements.append(Spacer(1, 12))
    table = Table(
        [[Paragraph(escape(value), style) for value in row] for row in _cells(snapshot)],
        colWidths=[190] + [570 / (len(_cells(snapshot)[0]) - 1)] * (len(_cells(snapshot)[0]) - 1),
        repeatRows=1,
    )
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    elements.append(table)
    SimpleDocTemplate(output, pagesize=landscape(A4), leftMargin=20, rightMargin=20, invariant=1).build(
        elements
    )
    return output.getvalue(), PDF_MEDIA
