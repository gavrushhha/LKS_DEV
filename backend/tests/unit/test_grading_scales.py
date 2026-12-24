"""Тесты HTTP-контракта, ORM-репозитория, валидации и отказов источника шкал."""

from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.core.grading_scale_deps import get_grading_scale_service
from app.main import app
from app.models.grading_management import GradingScaleVersion
from app.models.grading_scale import GradingScale as GradingScaleModel
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.schemas.dictionaries import DictionaryResult, DictionarySearch, GradingScale, GradingScaleCreate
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
    service.list_scales = AsyncMock(
        return_value=DictionaryResult(
            items=[GradingScale.model_validate(row) for row in rows], truncated=False
        )
    )
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)

    response = await client.get(
        "/api/v1/dictionaries/grading-scales", params={"q": "я"}, headers={"Authorization": "Bearer test"}
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == rows
    service.list_scales.assert_awaited_once()


async def test_repository_reads_orm_model_with_schema_translate_map() -> None:
    """Читать шкалы через ORM-модель GradingScale с поддержкой schema_translate_map."""
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )
    GradingScaleModel.__table__.create(engine)
    GradingScaleVersion.__table__.create(engine)
    scale_id = UUID("9167180b-d48f-4a43-8c7d-34f1ff25c7ee")
    with Session(engine) as db:
        db.add(
            GradingScaleModel(
                id=scale_id,
                name="Пятибалльная",
                values=["2", "3", "4", "5"],
                pass_value="3",  # noqa: S106
                brs_thresholds=[{"min_points": 60, "grade": "3"}],
            )
        )
        db.commit()
        session = Mock(spec=AsyncSession)
        session.scalars = AsyncMock(side_effect=db.scalars)
        result = await GradingScaleRepository(session).search(DictionarySearch(q="я"))
    engine.dispose()
    assert len(result.items) == 1
    assert result.items[0].id == scale_id
    assert result.items[0].pass_value == "3"  # noqa: S105
    assert result.items[0].brs_thresholds is not None and result.items[0].brs_thresholds[0].grade == "3"


@pytest.mark.parametrize("optional", [{}, {"pass_value": None, "brs_thresholds": None}])
async def test_unfilled_optional_fields_remain_null(client, monkeypatch, optional):
    """Сохранить явный null для пропущенных или пустых необязательных полей шкалы."""
    record = {"id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee", "name": "Зачётная", "values": ["Да", "Нет"]}
    service = Mock(spec=GradingScaleService)
    service.list_scales = AsyncMock(
        return_value=DictionaryResult(items=[GradingScale.model_validate(record | optional)], truncated=False)
    )
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.get(
        "/api/v1/dictionaries/grading-scales", params={"q": "я"}, headers={"Authorization": "Bearer test"}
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
    session.scalars.side_effect = failure
    service = GradingScaleService(GradingScaleRepository(session))
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.get(
        "/api/v1/dictionaries/grading-scales", params={"q": "я"}, headers={"Authorization": "Bearer test"}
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
    scalars = Mock()
    scalars.all.return_value = [record]
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = scalars
    with pytest.raises(ApiError) as exc:
        await GradingScaleRepository(session).search(DictionarySearch(q="я"))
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
    scalars = Mock()
    scalars.all.return_value = [record]
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = scalars
    service = GradingScaleService(GradingScaleRepository(session))
    monkeypatch.setitem(app.dependency_overrides, get_grading_scale_service, lambda: service)
    response = await client.get(
        "/api/v1/dictionaries/grading-scales", params={"q": "я"}, headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 503
    assert response.json()["code"] == "schedule_source_unavailable"
    assert response.json()["trace_id"]


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"name": "", "values": ["4"]},
        {"name": "Шкала", "values": []},
        {"name": "Шкала", "values": [""]},
        {"name": "Шкала", "values": ["4"], "pass_value": "3"},
        {"name": "Шкала", "values": ["4"], "brs_thresholds": [{"min_points": 60, "grade": ""}]},
        {"name": "Шкала", "values": ["4"], "brs_thresholds": [{"min_points": 60, "grade": "5"}]},
        {"name": "Шка\x00ла", "values": ["3"]},
        {"name": "Шкала", "values": ["\x00"]},
        {"name": "Шкала", "values": ["\x00"], "pass_value": "\x00"},
        {"name": "Шкала", "values": ["\x00"], "brs_thresholds": [{"min_points": 0, "grade": "\x00"}]},
    ],
)
def test_grading_scale_schema_validates_values_and_consistency(bad_payload):
    """Отклонять пустые значения, а также pass_value и пороги БРС вне допустимого списка values."""
    with pytest.raises(ValidationError):
        GradingScale.model_validate({"id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee", **bad_payload})


def test_local_scale_create_checks_values_and_rejects_client_id() -> None:
    """Проверить поля нового шаблона и не принимать его идентификатор от клиента."""
    payload = {"name": "Тестовая шкала", "values": ["2", "3"], "pass_value": "3"}
    assert GradingScaleCreate.model_validate(payload).pass_value == "3"  # noqa: S105
    with pytest.raises(ValidationError):
        GradingScaleCreate.model_validate(payload | {"pass_value": "5"})
    with pytest.raises(ValidationError):
        GradingScaleCreate.model_validate(payload | {"id": "9167180b-d48f-4a43-8c7d-34f1ff25c7ee"})
