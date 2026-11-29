"""Расписание — только чтение из БД Тандема (ТЗ, раздел 5)."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.config import settings
from app.core.deps import User, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceStatus
from app.services.schedule_service import ScheduleService

router = APIRouter(prefix="/schedule", tags=["Schedule"])
source_status_router = APIRouter(prefix="/schedule", tags=["System"])

PERIOD_LIMIT_DAYS = 92


async def get_schedule_snapshot_key() -> str | None:
    """До подключения общего ключа Т3.1 выборка обслуживается без снимка."""
    # TODO(T3.1): подключить build_schedule_cache_key с областью доступа, фильтрами и страницей.
    return None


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
    cache_key: Annotated[str | None, Depends(get_schedule_snapshot_key)],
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
    """TODO(T4.1): валидация фильтров, кэш Redis, выборка из source/tandem."""
    _ = (group_id, teacher_id, room_id, student_id, lesson_type, include_cancelled, view, limit, cursor)
    result = await ScheduleService().get_schedule(
        user=user,
        date_from=date_from,
        date_to=date_to,
        cache_key=cache_key,
        snapshots=request.app.state.schedule_snapshots,
        breaker=request.app.state.schedule_breaker,
    )
    response.headers["X-Data-Stale"] = "true" if result.is_stale else "false"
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

    if fields is None:
        return SourceStatus(mode=settings.tandem_mode)

    return SourceStatus.from_stored_fields(fields, now=datetime.now(UTC))
