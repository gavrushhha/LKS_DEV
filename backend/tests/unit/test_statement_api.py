"""Проверки обработчика списка ведомостей."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import Response

from app.api.v1.statements import get_statement_read_scope, list_statements
from app.core.deps import User
from app.core.errors import ApiError
from app.main import app
from app.models.journal import StatementStatus
from app.repositories.statement_repository import StatementReadScope


def finish(coroutine):
    """Выполнить корутину с подменёнными зависимостями без операций ввода-вывода."""
    with pytest.raises(StopIteration) as result:
        coroutine.send(None)
    return result.value.value


def test_list_passes_filters_and_returns_saved_rows() -> None:
    """Передать фильтры в репозиторий и вернуть снимок ведомости."""
    offering_id = uuid4()
    item = SimpleNamespace(
        id=uuid4(),
        offering_id=offering_id,
        period_id=uuid4(),
        version=1,
        status="draft",
        rows=[],
        formed_at=None,
        closed_at=None,
    )
    repository = SimpleNamespace(list=AsyncMock(return_value=[item]))
    response = Response()
    result = finish(
        list_statements(
            response,
            StatementReadScope(all_offerings=True),
            repository,
            offering_id,
            None,
            StatementStatus.DRAFT,
            5,
            2,
        )
    )
    assert result.items[0].id == item.id
    assert result.limit == 5
    assert response.headers["cache-control"] == "no-store"
    assert repository.list.await_args.kwargs["offering_id"] == offering_id
    assert repository.list.await_args.kwargs["status"] == StatementStatus.DRAFT
    assert repository.list.await_args.kwargs["offset"] == 2


@pytest.mark.parametrize(
    "role, expected", [("student", 403), ("parent", 403), ("teacher", 503), ("curator", 503)]
)
def test_access_is_closed_until_relationships_are_available(role: str, expected: int) -> None:
    """Не предоставлять доступ без роли или подтверждённых связей."""
    user = User(id="user", login="user", roles=(role,))
    with pytest.raises(ApiError) as error:
        get_statement_read_scope(user).send(None)
    assert error.value.status_code == expected


def test_list_is_registered_with_filters_and_pagination() -> None:
    """Проверить регистрацию маршрута и ограничение параметров в OpenAPI приложения."""
    endpoint = app.openapi()["paths"]["/api/v1/statements"]["get"]
    parameters = {parameter["name"]: parameter for parameter in endpoint["parameters"]}
    assert {"offering_id", "period_id", "status", "limit", "offset"}.issubset(parameters)
    assert parameters["limit"]["schema"]["maximum"] == 100
    assert parameters["offset"]["schema"]["minimum"] == 0
