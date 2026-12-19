"""Регистрация и статус документов преподавателя в выбранном провайдере СЭД."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from app.api.v1.teacher_docs import ServiceDep, _no_store
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.lks_db import LksSessionDep
from app.integrations.sed import SedProvider, get_sed_provider
from app.schemas.doc_sed import DocSedResult
from app.services.doc_sed import DocSedService

router = APIRouter(
    prefix="/teacher-docs",
    tags=["Teacher documents"],
    dependencies=[Depends(_no_store)],
    responses={
        code: {
            "description": description,
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for code, description in (
            (400, "Некорректный идентификатор"),
            (401, "Требуется аутентификация"),
            (403, "Нет прав на документ или операцию"),
            (404, "Документ или регистрация не найдены"),
            (409, "Документ не согласован или вложение не подтверждено"),
            (501, "Боевой провайдер СЭД ещё не реализован"),
            (503, "База данных, проверка прав или провайдер недоступны"),
        )
    },
)


def get_doc_sed_service(
    session: LksSessionDep,
    docs: ServiceDep,
    provider: Annotated[SedProvider, Depends(get_sed_provider)],
) -> DocSedService:
    """Собрать сервис с общей сессией и заменяемым провайдером."""
    return DocSedService(session, docs, provider)


SedServiceDep = Annotated[DocSedService, Depends(get_doc_sed_service)]


@router.post(
    "/{doc_id}/sed/register",
    operation_id="registerTeacherDocSed",
    summary="Зарегистрировать свой документ в СЭД",
)
async def register(doc_id: UUID, user: CurrentUser, service: SedServiceDep) -> DocSedResult:
    """Зарегистрировать согласованный документ без клиентской подмены его полей."""
    return await service.register(user, doc_id)


@router.get(
    "/{doc_id}/sed", operation_id="getTeacherDocSed", summary="Прочитать статус своего документа в СЭД"
)
async def status(doc_id: UUID, user: CurrentUser, service: SedServiceDep) -> DocSedResult:
    """Получить внешний идентификатор и состояние от выбранного провайдера."""
    return await service.status(user, doc_id)
