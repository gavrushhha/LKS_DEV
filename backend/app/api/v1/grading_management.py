"""Реальные операции версий локальных шаблонов и workflow схем offerings."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends

from app.core.access_deps import AccessClientDep
from app.core.deps import CurrentUser
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.core.grading_scale_deps import ResourceGradingScaleServiceDep
from app.core.lks_db import LksSessionDep
from app.schemas.dictionaries import GradingScale
from app.schemas.grading_management import (
    ControlElementCreate,
    ControlElementPatch,
    GradingScaleReplace,
    GradingScaleVersionResponse,
    OfferingSchemeResponse,
    SchemeAction,
    SchemeAssign,
    SchemeWeights,
)
from app.services.grading_management import LocalScaleVersions
from app.services.offering_grading import OfferingGradingService

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": title,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, title in (
        (400, "Некорректный запрос"),
        (401, "Требуется аутентификация"),
        (403, "Недостаточно прав"),
        (404, "Ресурс не найден"),
        (409, "Состояние или версия несовместимы"),
        (503, "Зависимость недоступна"),
    )
}
router = APIRouter(tags=["Grading scales"], responses=ERRORS)


async def get_versions(
    session: LksSessionDep,
    access: AccessClientDep,
    reader: ResourceGradingScaleServiceDep,
) -> LocalScaleVersions:
    """Собрать версии с общим scoped-чтением и обязательным access."""
    return LocalScaleVersions(session, access, reader)


async def get_schemes(session: LksSessionDep, access: AccessClientDep) -> OfferingGradingService:
    """Собрать workflow на общем identity/access и БД ЛКС."""
    return OfferingGradingService(session, access)


Versions = Annotated[LocalScaleVersions, Depends(get_versions)]
Schemes = Annotated[OfferingGradingService, Depends(get_schemes)]


@router.get(
    "/grading-scales/{scale_id}", operation_id="getGradingScaleVersion", summary="Версия локального шаблона"
)
async def get_version(scale_id: UUID, user: CurrentUser, service: Versions) -> GradingScaleVersionResponse:
    """Прочитать только связанную или разрешённую сервером версию."""
    return await service.read(user, scale_id)


@router.patch(
    "/grading-scales/{scale_id}",
    operation_id="versionGradingScale",
    summary="Создать новую версию шаблона",
    status_code=201,
)
async def version_scale(
    scale_id: UUID, data: GradingScaleReplace, user: CurrentUser, service: Versions
) -> GradingScaleVersionResponse:
    """Сохранить новую версию без неявной миграции offerings и оценок."""
    return await service.replace(user, scale_id, data)


@router.delete(
    "/grading-scales/{scale_id}",
    operation_id="deleteUnusedGradingScale",
    summary="Удалить неиспользованную версию",
    status_code=204,
)
async def delete_scale(scale_id: UUID, user: CurrentUser, service: Versions) -> None:
    """Отклонить удаление используемой или исторической версии."""
    await service.delete(user, scale_id)


@router.post(
    "/grading-scales/{scale_id}/archive",
    operation_id="archiveGradingScale",
    summary="Архивировать версию шаблона",
)
async def archive_scale(scale_id: UUID, user: CurrentUser, service: Versions) -> GradingScaleVersionResponse:
    """Скрыть из нового выбора, сохранив исторические связи."""
    return await service.archive(user, scale_id)


@router.get(
    "/journal/offerings/{offering_id}/grading-scheme",
    operation_id="getOfferingGradingScheme",
    summary="Применимая схема БРС",
)
async def read_scheme(offering_id: UUID, user: CurrentUser, service: Schemes) -> OfferingSchemeResponse:
    """Прочитать применимые настройки без чужого контингента или неразрешённых draft-редакций."""
    return await service.read(user, offering_id)


@router.get(
    "/journal/offerings/{offering_id}/grading-scheme/templates",
    operation_id="listOfferingGradingTemplates",
    summary="Доступные шаблоны для дисциплины",
)
async def list_templates(offering_id: UUID, user: CurrentUser, service: Schemes) -> list[GradingScale]:
    """Прочитать варианты выбора без глобального доступа к чужим дисциплинам."""
    return await service.templates(user, offering_id)


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme",
    operation_id="assignOfferingGradingScheme",
    summary="Назначить draft-схему",
)
async def assign_scheme(
    offering_id: UUID, data: SchemeAssign, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Выбрать шаблон своего offering либо управляемой зоны с отдельным assign."""
    return {"revision_id": await service.assign(user, offering_id, data)}


@router.patch(
    "/journal/offerings/{offering_id}/grading-scheme",
    operation_id="editOfferingGradingWeights",
    summary="Изменить draft-веса и ЭК",
)
async def edit_scheme(
    offering_id: UUID, data: SchemeWeights, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Изменить свою draft-схему в разрешённой роли и области."""
    return {"revision_id": await service.edit(user, offering_id, data)}


@router.delete(
    "/journal/offerings/{offering_id}/grading-scheme/control-elements/{element_id}",
    operation_id="archiveOfferingControlElement",
    summary="Архивировать работу с сохранением оценок",
)
async def archive_control(
    offering_id: UUID, element_id: UUID, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Исключить работу из новой формулы без удаления её оценок и истории."""
    revision, identifier = await service.control(user, offering_id, element_id, None)
    return {"revision_id": revision, "element_id": identifier}


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/control-elements",
    operation_id="createOfferingControlElement",
    summary="Добавить пустую контрольную работу в draft",
    status_code=201,
)
async def create_control(
    offering_id: UUID, data: ControlElementCreate, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Создать локальную работу без оценок; доставка настроек планируется после apply."""
    revision, identifier = await service.control(user, offering_id, None, data)
    return {"revision_id": revision, "element_id": identifier}


@router.patch(
    "/journal/offerings/{offering_id}/grading-scheme/control-elements/{element_id}",
    operation_id="updateOfferingControlElement",
    summary="Изменить название или вес работы в draft",
)
async def patch_control(
    offering_id: UUID, element_id: UUID, data: ControlElementPatch, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Изменить работу без переноса оценок или смены занятия."""
    revision, identifier = await service.control(user, offering_id, element_id, data)
    return {"revision_id": revision, "element_id": identifier}


@router.delete(
    "/journal/offerings/{offering_id}/grading-scheme",
    operation_id="deleteUnusedOfferingScheme",
    summary="Удалить неиспользованный draft",
    status_code=204,
)
async def delete_scheme(offering_id: UUID, user: CurrentUser, service: Schemes) -> None:
    """Удалить только неиспользованное назначение без ведомости и учебных записей."""
    await service.unlink(user, offering_id, delete=True)


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/unlink",
    operation_id="unlinkUnusedOfferingScheme",
    summary="Отвязать неиспользованный draft",
    status_code=204,
)
async def unlink_scheme(offering_id: UUID, user: CurrentUser, service: Schemes) -> None:
    """Отвязать назначение без удаления истории редакций."""
    await service.unlink(user, offering_id)


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/submit",
    operation_id="submitOfferingGradingScheme",
    summary="Отправить настройки на согласование",
)
async def submit_scheme(
    offering_id: UUID, data: SchemeAction, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Зафиксировать текущую draft-редакцию в review."""
    return {"revision_id": await service.transition(user, offering_id, "submit", data)}


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/approve",
    operation_id="approveOfferingGradingScheme",
    summary="Согласовать настройки",
)
async def approve_scheme(
    offering_id: UUID, data: SchemeAction, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Проверить отдельный grant УО и запрет согласования собственной редакции."""
    return {"revision_id": await service.transition(user, offering_id, "approve", data)}


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/return",
    operation_id="returnOfferingGradingScheme",
    summary="Вернуть настройки с причиной",
)
async def return_scheme(
    offering_id: UUID, data: SchemeAction, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Сохранить прежнюю review-редакцию и создать новый draft."""
    return {"revision_id": await service.transition(user, offering_id, "return", data)}


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/recall",
    operation_id="recallOfferingGradingScheme",
    summary="Отозвать согласование настроек",
)
async def recall_scheme(
    offering_id: UUID, data: SchemeAction, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Создать новый draft, сохранив историю и прежнюю применённую формулу."""
    return {"revision_id": await service.recall(user, offering_id, data)}


@router.post(
    "/journal/offerings/{offering_id}/grading-scheme/apply",
    operation_id="applyOfferingGradingScheme",
    summary="Явно применить approved-редакцию",
)
async def apply_scheme(
    offering_id: UUID, data: SchemeAction, user: CurrentUser, service: Schemes
) -> dict[str, UUID]:
    """Повторно проверить все оценки и сохранить активную версию без обновления ведомости."""
    return {"revision_id": await service.transition(user, offering_id, "apply", data)}
