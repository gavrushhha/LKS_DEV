"""Тесты HTTP-контракта, незаполненных полей и отказов источника шкал."""

from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.grading_scale_deps import get_grading_scale_service
from app.main import app
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.schemas.dictionaries import GradingScale
from app.services.grading_scale_service import GradingScaleService


@pytest.mark.parametrize("has_scales", [True, False])
async def test_grading_scales_response(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    has_scales: bool,
) -> None:
    """Подменить сервис через Depends без обязательного мокирования AsyncSession."""
    scale = {
        "id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee",
        "name": "Пятибалльная",
        "values": ["2", "3", "4", "5"],
        "pass_value": "3",
        "brs_thresholds": [{"min_points": 75.5, "grade": "4"}],
    }
    rows = [scale] if has_scales else []

    service = Mock(spec=GradingScaleService)
    service.list_scales = AsyncMock(return_value=[GradingScale.model_validate(row) for row in rows])
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)

    response = await client.get(
        "/api/v1/dictionaries/grading-scales", headers={"Authorization": "Bearer test"}
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == rows
    service.list_scales.assert_awaited_once()


@pytest.mark.parametrize("optional", [{}, {"pass_value": None, "brs_thresholds": None}])
async def test_unfilled_optional_fields_remain_null(client, monkeypatch, optional):
    """Сохранить явный null для пропущенных или пустых необязательных полей шкалы."""
    record = {"id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee", "name": "Зачётная", "values": ["Да", "Нет"]}
    service = Mock(spec=GradingScaleService)
    service.list_scales = AsyncMock(return_value=[GradingScale.model_validate(record | optional)])
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.get(
        "/api/v1/dictionaries/grading-scales", headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 200
    assert response.json() == [record | {"pass_value": None, "brs_thresholds": None}]


@pytest.mark.parametrize(
    "failure",
    [
        OperationalError("query", {}, Exception("sensitive database detail")),
        ConnectionRefusedError("sensitive database detail"),
        TimeoutError("sensitive database detail"),
    ],
)
async def test_sqlalchemy_error_returns_problem_json(client, monkeypatch, failure):
    """Преобразовать отказ SQLAlchemy в 503 без утечки текста исключения."""
    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = failure
    service = GradingScaleService(GradingScaleRepository(session))
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.get(
        "/api/v1/dictionaries/grading-scales", headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    assert response.json()["trace_id"]
    assert response.headers["content-type"].startswith("application/problem+json")
    assert "sensitive" not in response.text


@pytest.mark.parametrize("missing", ["id", "name", "values"])
async def test_missing_required_database_fields_are_controlled(missing):
    """Отклонить неполную запись БД без частичного успешного ответа."""
    record = {"id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee", "name": "Шкала", "values": ["Да"]}
    record.pop(missing)
    result = Mock()
    result.mappings.return_value = [record]
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = result
    with pytest.raises(ApiError) as exc:
        await GradingScaleRepository(session).list_all()
    assert exc.value.status_code == 503
    assert exc.value.code == "schedule_source_unavailable"


@pytest.mark.parametrize("points", ["NaN", "Infinity", "-Infinity", "1e400", "60.5", True, False])
async def test_nonfinite_or_nonnumeric_brs_threshold_returns_controlled_error(client, monkeypatch, points):
    """Не принимать нечисловой или строковый/булев порог из JSONB."""
    record = {
        "id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee",
        "name": "Шкала",
        "values": ["4"],
        "brs_thresholds": [{"min_points": points, "grade": "4"}],
    }
    result = Mock()
    result.mappings.return_value = [record]
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = result
    service = GradingScaleService(GradingScaleRepository(session))
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.get(
        "/api/v1/dictionaries/grading-scales", headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    assert response.json()["trace_id"]
