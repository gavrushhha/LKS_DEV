"""Ведомости (ТЗ, раздел 7)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.lks_db import LksSessionDep
from app.core.statement_access import statement_read_scope
from app.models.journal import StatementStatus
from app.repositories.statement_repository import StatementReadScope, StatementRepository
from app.schemas.statements import StatementList, StatementRead

router = APIRouter(prefix="/statements", tags=["Statements"])


async def get_statement_repository(session: LksSessionDep) -> StatementRepository:
    """Получить репозиторий ведомостей для текущего запроса."""
    return StatementRepository(session)


async def get_statement_read_scope(user: CurrentUser) -> StatementReadScope:
    """Проверить роль и получить подтверждённую область доступа."""
    roles = set(user.roles)
    if not roles.intersection({"teacher", "curator", "methodist", "admin"}):
        raise ApiError(403, "insufficient_scope", "Недостаточно прав для просмотра ведомостей")
    if not roles.intersection({"methodist", "admin"}):
        # TODO(T10.1): подключить подтверждённые связи преподавателя и куратора.
        raise ApiError(503, "statement_access_unavailable", "Проверка доступа к ведомостям недоступна")
    return statement_read_scope(user)


@router.get("", response_model=StatementList, summary="Список ведомостей")
async def list_statements(
    response: Response,
    scope: Annotated[StatementReadScope, Depends(get_statement_read_scope)],
    repository: Annotated[StatementRepository, Depends(get_statement_repository)],
    offering_id: UUID | None = None,
    period_id: UUID | None = None,
    status: StatementStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> StatementList:
    """Получить страницу ведомостей в доступной пользователю области."""
    statements = await repository.list(
        scope, offering_id=offering_id, period_id=period_id, status=status, limit=limit, offset=offset
    )
    response.headers["Cache-Control"] = "no-store"
    return StatementList(
        items=[StatementRead.model_validate(item) for item in statements], limit=limit, offset=offset
    )


@router.post("", status_code=201, summary="Сформировать ведомость")
async def create_statement() -> dict[str, object]:
    """TODO(T12.2)."""
    raise NotImplementedError


@router.get("/{statement_id}", summary="Получить ведомость")
async def get_statement(statement_id: str) -> dict[str, object]:
    """TODO(T12.1)."""
    raise NotImplementedError(statement_id)


@router.get("/{statement_id}/pdf", summary="Скачать ведомость в PDF")
async def download_statement_pdf(statement_id: str) -> bytes:
    """TODO(T12.3)."""
    raise NotImplementedError(statement_id)


@router.post("/{statement_id}/close", summary="Закрыть ведомость")
async def close_statement(statement_id: str) -> dict[str, object]:
    """TODO(T12.4): блокировка правок, событие statement.closed."""
    raise NotImplementedError(statement_id)
