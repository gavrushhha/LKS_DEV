"""Проверки каталога и схемы параметров отчётов."""

from io import BytesIO
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from pydantic import ValidationError
from pypdf import PdfReader

from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.domain.report_types import ReportFormat, ReportType
from app.main import app
from app.schemas.reports import ReportParameters, ReportTemplate
from app.services.report_catalog import get_report_template, get_template_file, list_report_types


def test_catalog_exposes_supported_types_formats_and_parameter_schema():
    """Проверить перечень отчётов и доступные параметры."""
    catalog = list_report_types()
    assert {item.type for item in catalog} == {"grades", "attendance"}
    for item in catalog:
        assert set(item.formats) == {"xlsx", "pdf"}
        properties = item.parameters_schema["properties"]
        assert isinstance(properties, dict)
        assert set(properties) == {"offering_id", "from", "to"}
        assert item.parameters_schema["additionalProperties"] is False
        assert item.parameters_schema["required"] == ["offering_id"]
        assert item.template_version == 1


@pytest.mark.parametrize("report_type", list(ReportType))
def test_template_matches_type(report_type):
    """Проверить наличие и пригодность каждого локального шаблона."""
    template = get_report_template(report_type)
    assert template.type == report_type
    assert template.title and template.sheet_name


@pytest.mark.parametrize("report_type", list(ReportType))
def test_template_files_open(report_type):
    """Проверить открытие файлов обоих форматов и содержание шаблонов."""
    xlsx = load_workbook(BytesIO(get_template_file(report_type, ReportFormat.XLSX)))
    template = get_report_template(report_type)
    assert xlsx.active.title == template.sheet_name
    assert xlsx.active.cell(2, 1).value
    pdf = PdfReader(BytesIO(get_template_file(report_type, ReportFormat.PDF)))
    assert len(pdf.pages) == 1
    assert pdf.pages[0].extract_text().strip()


def test_parameters_validate_required_offering_and_period():
    """Отклонить отсутствующий offering и обратный порядок дат."""
    with pytest.raises(ValidationError):
        ReportParameters.model_validate({})
    with pytest.raises(ValidationError):
        ReportParameters.model_validate(
            {"offering_id": str(uuid4()), "from": "2026-02-02", "to": "2026-02-01"}
        )
    result = ReportParameters.model_validate({"offering_id": str(uuid4()), "from": "2026-02-01"})
    assert result.date_from.isoformat() == "2026-02-01"


@pytest.mark.parametrize("sheet_name", ["a/b", "a:b", "'лист", "лист'", "a[b]"])
def test_template_rejects_invalid_excel_sheet_name(sheet_name):
    """Отклонить имена листов, которые нельзя записать в Excel."""
    with pytest.raises(ValidationError):
        ReportTemplate(type=ReportType.GRADES, title="Отчёт", sheet_name=sheet_name, version=1)


@pytest.mark.parametrize(
    "role,allowed,status",
    [
        ("teacher", True, 200),
        ("methodist", True, 200),
        ("admin", True, 200),
        ("student", True, 403),
        ("teacher", False, 403),
    ],
)
async def test_catalog_requires_role_and_resource_access(role, allowed, status, monkeypatch):
    """Проверить роли и обязательное разрешение на каталог."""
    access = AsyncMock()
    access.has_access.return_value = allowed
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", (role,)))
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/reports/types")
    assert response.status_code == status
    if role != "student":
        access.has_access.assert_awaited_once_with("1", "reports", "catalog", "read")


async def test_catalog_access_unavailable_returns_503(monkeypatch):
    """Не выдавать каталог при недоступности проверки доступа."""
    access = AsyncMock()
    access.has_access.side_effect = ApiError(503, "access_unavailable", "Проверка прав недоступна")
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("1", "user", ("teacher",)))
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/reports/types")
    assert response.status_code == 503
