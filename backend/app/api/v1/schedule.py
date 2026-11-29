"""Расписание — чтение снимков Т2 в БД ЛКС с кэшированием."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.config import settings
from app.core.deps import User, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError
from app.core.schedule_deps import get_schedule_service
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceStatus
from app.services.schedule_service import ScheduleService
from app.services.snapshot_source_status import read_snapshot_source_status

router = APIRouter(prefix="/schedule", tags=["Schedule"])
source_status_router = APIRouter(prefix="/schedule", tags=["System"])


@router.get(
    "",
    response_model=ScheduleList,
    summary="Расписание за период",
    responses={
        200: {"headers": {"X-Data-Stale": {"schema": {"type": "string", "enum": ["true", "false"]}}}},
        503: {
            "description": "Источник расписания недоступен и снимок отсутствует",
            "content": {
                PROBLEM_CONTENT_TYPE: {
                    "schema": {
                        "type": "object",
                        "required": ["type", "title", "status", "code"],
                        "properties": {
                            "type": {"type": "string"},
                            "title": {"type": "string"},
                            "status": {"type": "integer", "const": 503},
                            "code": {"type": "string", "const": "schedule_source_unavailable"},
                            "detail": {"type": "string"},
                            "trace_id": {"type": "string"},
                        },
                    }
                }
            },
        },
    },
)
async def get_schedule(
    request: Request,
    response: Response,
    date_from: Annotated[date, Query()],
    date_to: Annotated[date, Query()],
    user: Annotated[
        User, Depends(require_roles("student", "teacher", "methodist", "curator", "admin", "parent"))
    ],
    service: Annotated[ScheduleService | None, Depends(get_schedule_service)],
    group_id: str | None = None,
    teacher_id: str | None = None,
    room_id: str | None = None,
    student_id: str | None = None,
    lesson_type: str | None = None,
    include_cancelled: bool = False,
    view: Literal["flat", "by_day"] = "flat",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> ScheduleList:
    """Получить расписание из свежего кэша, Т2 или резервной копии."""
    if date_from > date_to or (date_to - date_from).days + 1 > settings.allowed_period_days:
        raise ApiError(400, "validation_error", "Недопустимый период расписания")

    if not any((group_id, teacher_id, room_id, student_id)):
        raise ApiError(
            400,
            "validation_error",
            "Нужен фильтр группы, преподавателя, аудитории или студента",
        )

    # TODO(T4.1): получить реальную область видимости пользователя.
    if not {"methodist", "admin"}.intersection(user.roles):
        raise ApiError(
            403,
            "insufficient_scope",
            "До подключения правил видимости нужна роль методиста или администратора",
        )

    if view != "flat":
        raise ApiError(501, "not_implemented", "Представление по дням ещё не реализовано")

    if service is None:
        raise ApiError(
            503,
            "schedule_source_unavailable",
            "Источник расписания ещё не подключён",
        )

    try:
        result = await service.read_schedule(
            user_id=user.id,
            roles=user.roles,
            access_scope=service.access_scope,
            date_from=date_from,
            date_to=date_to,
            group_id=group_id,
            teacher_id=teacher_id,
            room_id=room_id,
            student_id=student_id,
            lesson_type=lesson_type,
            include_cancelled=include_cancelled,
            view=view,
            limit=limit,
            cursor=cursor,
            snapshots=request.app.state.schedule_snapshots,
            breaker=request.app.state.schedule_breaker,
        )
    except ValueError as exc:
        raise ApiError(
            400,
            "validation_error",
            "Неверные параметры расписания",
            detail=str(exc),
        ) from exc
    except ConnectionError as exc:
        raise ApiError(
            503,
            "schedule_source_unavailable",
            "Источник расписания недоступен",
        ) from exc

    is_stale = result.is_stale
    if settings.tandem_mode == "snapshot":
        # Известный сбой синхронизации делает прежний снимок резервным и до 24 часов.
        sync_status = await request.app.state.schedule_source_status.load()
        is_stale = is_stale or bool(sync_status and sync_status.get("last_error"))
    response.headers["X-Data-Stale"] = "true" if is_stale else "false"
    return result.schedule


@router.get("/entries/{entry_id}", response_model=ScheduleEntry, summary="Карточка занятия")
async def get_schedule_entry(entry_id: str) -> ScheduleEntry:
    """TODO(T4.2)."""
    raise NotImplementedError(entry_id)


@router.get("/rooms/{room_id}/occupancy", summary="Занятость аудитории за день")
async def get_room_occupancy(room_id: str, date_: Annotated[date, Query(alias="date")]) -> dict[str, object]:
    """TODO(T4.3)."""
    raise NotImplementedError((room_id, date_))


@router.get("/bell-schedules", summary="Звонковое расписание")
async def list_bell_schedules() -> list[dict[str, object]]:
    """TODO(T4.4)."""
    raise NotImplementedError


@source_status_router.get(
    "/source-status",
    response_model=SourceStatus,
    response_model_exclude_unset=True,
    operation_id="getScheduleSourceStatus",
    summary="Состояние источника расписания",
    description=(
        "Диагностика для фронтенда и мониторинга: режим доступа к источнику, время последнего\n"
        "успешного чтения, отставание, признак устаревания данных."
    ),
    response_description="Состояние источника",
)
async def get_source_status(request: Request, response: Response) -> SourceStatus:
    """Возвращает последнее известное состояние источника расписания."""
    response.headers["Cache-Control"] = "no-store"
    fields: dict[str, str] | None = await request.app.state.schedule_source_status.load()

    if settings.tandem_mode == "snapshot":
        return await read_snapshot_source_status(
            request.app.state.schedule_status_repository, fields, now=datetime.now(UTC)
        )

    if fields is None:
        return SourceStatus(mode=settings.tandem_mode)

    return SourceStatus.from_stored_fields(fields, now=datetime.now(UTC))
