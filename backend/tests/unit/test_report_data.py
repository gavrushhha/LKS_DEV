"""Проверки сборки данных через адаптеры предметных сервисов."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.deps import User
from app.core.errors import ApiError
from app.core.report_deps import get_report_data_service
from app.domain.report_types import ReportType
from app.repositories.journal_summary import SummaryInputs
from app.schemas.reports import ReportParameters
from app.services.journal_summary import JournalSummaryService
from app.services.report_data import ReportDataService, SummaryReportAdapter


@pytest.mark.parametrize("report_type", [ReportType.GRADES, ReportType.ATTENDANCE])
async def test_empty_summary_produces_empty_report(report_type):
    """Пустая сводка даёт пустые строки без ошибки."""
    summary = AsyncMock()
    user = User(str(uuid4()), "teacher", ("teacher",))
    params = ReportParameters(offering_id=uuid4())
    summary.read.return_value = SimpleNamespace(offering_id=params.offering_id, students=[])
    service = ReportDataService({report_type: SummaryReportAdapter(summary, report_type)})
    assert await service.build(user, report_type, params) == []
    summary.read.assert_awaited_once_with(user, params.offering_id)


@pytest.mark.parametrize(
    "report_type,expected",
    [
        (ReportType.GRADES, {"student": "Иван", "avg": 4.0, "brs_points": 73.5}),
        (ReportType.ATTENDANCE, {"student": "Иван", "absences": 2, "lates": 1}),
    ],
)
async def test_summary_values_are_not_recalculated(report_type, expected):
    """Передать в отчёт значения, полученные из сводки."""
    row = SimpleNamespace(student=SimpleNamespace(name="Иван"), avg=4.0, brs_points=73.5, absences=2, lates=1)
    summary = AsyncMock()
    user = User(str(uuid4()), "teacher", ("teacher",))
    adapter = SummaryReportAdapter(summary, report_type)
    params = ReportParameters(offering_id=uuid4())
    summary.read.return_value = SimpleNamespace(offering_id=params.offering_id, students=[row])
    assert await adapter.read(user, params) == [expected]


async def test_rejects_summary_for_another_offering():
    """Не передавать данные ошибочно возвращённой чужой дисциплины."""
    summary = AsyncMock()
    summary.read.return_value = SimpleNamespace(offering_id=uuid4(), students=[])
    adapter = SummaryReportAdapter(summary, ReportType.GRADES)
    with pytest.raises(ApiError) as error:
        await adapter.read(User("1", "user", ("teacher",)), ReportParameters(offering_id=uuid4()))
    assert error.value.code == "report_source_mismatch"


async def test_denial_and_unavailable_source_are_not_hidden():
    """Не скрывать ошибки доступа или отсутствие источника нагрузки."""
    user = User(str(uuid4()), "teacher", ("teacher",))
    params = ReportParameters(offering_id=uuid4())
    summary = AsyncMock()
    summary.read.side_effect = ApiError(403, "insufficient_scope", "Нет доступа")
    service = ReportDataService({ReportType.GRADES: SummaryReportAdapter(summary, ReportType.GRADES)})
    with pytest.raises(ApiError) as denied:
        await service.build(user, ReportType.GRADES, params)
    assert denied.value.status_code == 403
    with pytest.raises(ApiError) as unavailable:
        await service.build(user, ReportType.WORKLOAD, params)
    assert unavailable.value.status_code == 503
    with pytest.raises(ApiError) as role_denied:
        await service.build(User("1", "student", ("student",)), ReportType.GRADES, params)
    assert role_denied.value.status_code == 403


async def test_period_is_not_silently_ignored():
    """Не выдавать сводку за весь период при запросе фильтра по датам."""
    summary = AsyncMock()
    params = ReportParameters.model_validate({"offering_id": str(uuid4()), "from": "2026-01-01"})
    with pytest.raises(ApiError) as error:
        await SummaryReportAdapter(summary, ReportType.GRADES).read(User("1", "user", ("teacher",)), params)
    assert error.value.code == "report_period_unsupported"
    summary.read.assert_not_awaited()


async def test_estimate_counts_without_loading_summary():
    """Крупный отчёт определяется по разрешённому числу студентов без чтения сводки."""
    summary = AsyncMock()
    summary.count_students.return_value = 10000
    user = User(str(uuid4()), "teacher", ("teacher",))
    params = ReportParameters(offering_id=uuid4())
    service = ReportDataService({ReportType.GRADES: SummaryReportAdapter(summary, ReportType.GRADES)})
    assert await service.estimate(user, ReportType.GRADES, params) == 10000
    summary.count_students.assert_awaited_once_with(user, params.offering_id)
    summary.read.assert_not_awaited()


@pytest.mark.parametrize("rows", [[], [{"planned_hours": 20, "actual_hours": 17}]])
async def test_workload_adapter_passes_through_authorized_source(rows):
    """Передать параметры и строки нагрузки без локального расчёта."""
    source = AsyncMock()
    source.read.return_value = rows
    user = User(str(uuid4()), "teacher", ("teacher",))
    params = ReportParameters(offering_id=uuid4())
    service = ReportDataService({ReportType.WORKLOAD: source})
    assert await service.build(user, ReportType.WORKLOAD, params) == rows
    source.read.assert_awaited_once_with(user, params)


async def test_workload_access_denial_is_propagated():
    """Не скрывать отказ предметного сервиса нагрузки."""
    source = AsyncMock()
    source.read.side_effect = ApiError(403, "insufficient_scope", "Нет доступа")
    service = ReportDataService({ReportType.WORKLOAD: source})
    with pytest.raises(ApiError) as error:
        await service.build(
            User("1", "user", ("teacher",)), ReportType.WORKLOAD, ReportParameters(offering_id=uuid4())
        )
    assert error.value.status_code == 403


@pytest.mark.parametrize("report_type", [ReportType.GRADES, ReportType.ATTENDANCE])
async def test_real_summary_service_denies_before_repository_read(report_type):
    """Не читать данные, если сервис сводки отказал в доступе."""
    access = AsyncMock()
    access.authorize.side_effect = ApiError(403, "insufficient_scope", "Нет доступа")
    repository = AsyncMock()
    calculation = AsyncMock()
    summary = JournalSummaryService(repository, access, calculation)
    service = get_report_data_service(summary)
    with pytest.raises(ApiError) as error:
        await service.build(
            User(str(uuid4()), "teacher", ("teacher",)),
            report_type,
            ReportParameters(offering_id=uuid4()),
        )
    assert error.value.status_code == 403
    repository.read.assert_not_awaited()
    calculation.calculate.assert_not_awaited()


@pytest.mark.parametrize("report_type", [ReportType.GRADES, ReportType.ATTENDANCE])
async def test_real_summary_service_returns_empty_report(report_type):
    """Проверить пустой результат через штатный сервис сводки."""
    offering_id = uuid4()
    repository = AsyncMock()
    repository.read.return_value = SummaryInputs(offering_id, None, (), (), (), (), True)
    access = AsyncMock()
    calculation = AsyncMock()
    calculation.calculate.return_value = []
    service = get_report_data_service(JournalSummaryService(repository, access, calculation))
    result = await service.build(
        User(str(uuid4()), "teacher", ("teacher",)), report_type, ReportParameters(offering_id=offering_id)
    )
    assert result == []
    access.authorize.assert_awaited_once()
    calculation.calculate.assert_awaited_once()
