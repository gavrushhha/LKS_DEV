"""Проверки текста двух готовых выгрузок без подмены общего заголовка."""

from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from pypdf import PdfReader

from app.schemas.statements import StatementResponse
from app.services.statement_export import render_statement


@pytest.mark.parametrize(
    "status,dated", [("closed", False), ("noMark", True), ("closed", True), ("noMark", False)]
)
@pytest.mark.parametrize("signed", ["unknown", "dated", "stub"])
def test_finished_exports_preserve_unknown_signature_and_closed_status(status, dated, signed):
    stamp = datetime(2026, 12, 12, tzinfo=UTC)
    signer = uuid4()
    snapshot = StatementResponse(
        id=uuid4(),
        imported_at=stamp,
        source_guid=uuid4(),
        offering_id=uuid4(),
        period_id=uuid4(),
        version=3,
        kind="regular",
        source_status=status,
        discipline="Алгебра",
        period="Осень",
        rows=[],
        closed_at=stamp if dated else None,
        signed_at=stamp if signed == "dated" else None,
        signed_by=signer if signed != "unknown" else None,
        signature_stub=signed != "unknown",
    )
    before = snapshot.model_dump()
    for extension in ("xlsx", "pdf"):
        content, _ = render_statement(snapshot, extension)
        if extension == "xlsx":
            sheet = load_workbook(BytesIO(content)).active
            text = "\n".join(str(row[0].value) for row in sheet)
        else:
            text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)
        if dated:
            assert "Закрытие: 2026-12-12T00:00:00+00:00" in text
        elif status == "closed":
            assert "Закрытие: закрыта, дата отсутствует в снимке" in text
        else:
            assert "Закрытие: не закрыта" in text
        if signed != "unknown":
            expected_date = "2026-12-12T00:00:00+00:00" if signed == "dated" else "дата отсутствует в снимке"
            assert f"Подпись: {expected_date}" in text
            assert str(signer) in text and "stub: да" in text
        else:
            assert "Подпись: нет сведений в снимке" in text
    assert snapshot.model_dump() == before


@pytest.mark.parametrize(
    "status,dated",
    [("formed", False), ("signed", False), ("draft", False), ("formed", True), ("unmapped", False)],
)
def test_export_fixation_stage_does_not_invent_missing_date(status, dated):
    stamp = datetime(2026, 12, 12, tzinfo=UTC)
    snapshot = StatementResponse(
        id=uuid4(),
        imported_at=stamp,
        source_guid=uuid4(),
        offering_id=uuid4(),
        period_id=uuid4(),
        version=1,
        kind="regular",
        source_status=status,
        discipline="Алгебра",
        period="Осень",
        rows=[],
        fixed_at=stamp if dated else None,
    )
    for extension in ("xlsx", "pdf"):
        content, _ = render_statement(snapshot, extension)
        if extension == "xlsx":
            text = str(load_workbook(BytesIO(content)).active["A5"].value)
        else:
            text = "".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)
        expected = (
            stamp.isoformat()
            if dated
            else (
                "зафиксирована, дата отсутствует в снимке"
                if status in {"formed", "signed"}
                else "не зафиксирована"
            )
        )
        assert "Фиксация: " + expected in text
        if not dated:
            assert snapshot.fixed_at is None


@pytest.mark.parametrize(
    "kind,title,rating",
    [
        ("regular", "Обычная ведомость", True),
        ("individual", "Индивидуальная ведомость", True),
        ("exam_sheet", "Экзаменационный лист", True),
        ("retake_1", "Ведомость ППА 1", True),
        ("retake_2", "Ведомость ППА 2", False),
        ("academic_difference", "Лист академической разницы", False),
    ],
)
def test_own_versioned_templates_for_six_kinds(kind, title, rating):
    from app.schemas.statements import StatementRow

    snapshot = StatementResponse(
        id=uuid4(),
        imported_at=datetime.now(UTC),
        source_guid=uuid4(),
        offering_id=uuid4(),
        period_id=uuid4(),
        version=1,
        kind=kind,
        source_status="readyClose",
        source_signature_confirmed=True,
        discipline="Алгебра",
        period="Осень",
        rows=[
            StatementRow(
                source_slot_id="10",
                student_id=uuid4(),
                student_name="Студент",
                group_id="1",
                current_rating="3.14159" if rating else None,
                final_points=0,
                total="0",
                final_mark="2",
            )
        ],
    )
    for extension in ("pdf", "xlsx"):
        content, _ = render_statement(snapshot, extension)
        if extension == "pdf":
            text = "".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)
        else:
            text = " ".join(str(cell.value) for row in load_workbook(BytesIO(content)).active for cell in row)
        assert title in text and "Бланк ЛКС lks_v1" in text
        assert "Подпись: подтверждены данные источника" in text
        assert ("3.14159" in text) is rating
        if not rating:
            assert "Текущий рейтинг не учитывается" in text
