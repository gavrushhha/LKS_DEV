"""Расписание — чтение снимков Т2 в БД ЛКС с кэшированием."""

import asyncio
import hashlib
import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings
from app.core.deps import User, require_roles
from app.core.errors import PROBLEM_CONTENT_TYPE, ApiError, problem_response
from app.core.logging import get_logger
from app.core.schedule_access import authorize_schedule, can_read_entry, unrestricted
from app.core.schedule_deps import get_bell_schedule_service, get_schedule_service
from app.core.schedule_sort import DEFAULT_SCHEDULE_SORT
from app.schemas.dictionaries import DICTIONARY_ID_PATTERN
from app.schemas.schedule import (
    BellSchedule,
    RoomBusyInterval,
    RoomOccupancy,
    ScheduleByDay,
    ScheduleDay,
    ScheduleEntry,
    ScheduleList,
    SourceStatus,
)
from app.services.bell_schedule_service import BellScheduleService
from app.services.schedule_fallback import ScheduleReadResult
from app.services.schedule_service import ScheduleService
from app.services.snapshot_source_status import read_snapshot_source_status

router = APIRouter(prefix="/schedule", tags=["Schedule"])
source_status_router = APIRouter(prefix="/schedule", tags=["System"])
_optional_bearer = HTTPBearer(auto_error=False, scheme_name="bearerAuth")
logger = get_logger(__name__)
SourceId = Annotated[str, Query(pattern=DICTIONARY_ID_PATTERN)]
LessonType = Literal["lecture", "practice", "lab", "seminar", "exam", "consultation", "other"]

_ENTITY_TAG = r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"'
_ENTITY_TAG_LIST = re.compile(rf"(?:{_ENTITY_TAG}[ \t]*)?(?:,[ \t]*(?:{_ENTITY_TAG}[ \t]*)?)*")
_SCHEDULE_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {
        "description": description,
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for code, description in (
        (400, "Некорректные параметры расписания"),
        (401, "Требуется аутентификация"),
        (403, "Недостаточно прав"),
        (409, "Расписание обновилось; начните чтение с первой страницы"),
        (501, "Запрошенные сведения не поддерживаются источником"),
        (503, "Источник недоступен или данные снимка неполны"),
    )
}


def _schedule_etag(schedule: ScheduleList, view: str = "flat") -> str:
    """Получить слабый валидатор публичного представления страницы."""
    # Время чтения меняется при каждом промахе кэша, даже для того же снимка.
    payload = schedule.model_dump_json(exclude={"items": {"__all__": {"source": {"fetched_at"}}}})
    if view != "flat":
        payload = f"{view}:{payload}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f'W/"{digest}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Сравнить валидаторы GET по правилам слабого сравнения."""
    if if_none_match is None:
        return False
    value = if_none_match.strip(" \t")
    if value == "*":
        return True
    if _ENTITY_TAG_LIST.fullmatch(value) is None:
        return False
    opaque_tag = etag.removeprefix("W/")
    return any(tag.removeprefix("W/") == opaque_tag for tag in re.findall(_ENTITY_TAG, value))


@router.get(
    "",
    response_model=ScheduleList | ScheduleByDay,
    operation_id="getSchedule",
    summary="Расписание за период",
    responses=_SCHEDULE_ERRORS
    | {
        200: {
            "headers": {
                "ETag": {"schema": {"type": "string"}},
                "Cache-Control": {"schema": {"type": "string"}},
                "X-Data-Stale": {"schema": {"type": "string", "enum": ["true", "false"]}},
            }
        },
        304: {
            "description": "Расписание не изменилось",
            "headers": {
                "ETag": {"schema": {"type": "string"}},
                "Cache-Control": {"schema": {"type": "string"}},
                "X-Data-Stale": {"schema": {"type": "string", "enum": ["true", "false"]}},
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
    group_id: SourceId | None = None,
    teacher_id: SourceId | None = None,
    room_id: SourceId | None = None,
    student_id: SourceId | None = None,
    lesson_type: LessonType | None = None,
    include_cancelled: bool = False,
    view: Literal["flat", "by_day"] = "flat",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
    sort: Annotated[str, Query(min_length=1, max_length=32)] = DEFAULT_SCHEDULE_SORT,
    if_none_match: Annotated[str | None, Header()] = None,
) -> ScheduleList | ScheduleByDay | Response:
    """Получить расписание из свежего кэша, Т2 или резервной копии."""
    if date_from > date_to:
        raise ApiError(400, "validation_error", "Недопустимый период расписания")
    if (date_to - date_from).days + 1 > settings.allowed_period_days:
        raise ApiError(400, "period_too_long", "Период выборки превышает допустимый лимит")

    if not any((group_id, teacher_id, room_id, student_id)):
        raise ApiError(
            400,
            "missing_filter",
            "Нужен фильтр группы, преподавателя, аудитории или студента",
        )

    authorize_schedule(user, group_id, teacher_id, student_id)

    known_parameters = {
        "date_from",
        "date_to",
        "group_id",
        "teacher_id",
        "room_id",
        "student_id",
        "lesson_type",
        "include_cancelled",
        "view",
        "limit",
        "cursor",
        "sort",
    }
    unknown_count = len(set(request.query_params) - known_parameters)
    if unknown_count:
        logger.warning("schedule_unknown_parameters", count=unknown_count)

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
            sort=sort,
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

    await _set_freshness_header(request, response, result)
    etag = _schedule_etag(result.schedule, view)
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "private, no-cache"
    # HTTP допускает несколько строк одного заголовка со списком валидаторов.
    validators = ",".join(request.headers.getlist("if-none-match")) if if_none_match is not None else None
    if _etag_matches(validators, etag):
        return Response(status_code=304, headers=dict(response.headers))
    if view == "by_day":
        days: dict[date, list[ScheduleEntry]] = {}
        for item in result.schedule.items:
            days.setdefault(item.date, []).append(item)
        return ScheduleByDay(
            items=[ScheduleDay(date=day, items=items) for day, items in days.items()],
            meta=result.schedule.meta,
        )
    return result.schedule


async def _set_freshness_header(request: Request, response: Response, result: ScheduleReadResult) -> None:
    """Выставить общий для списка и карточки признак устаревания расписания."""
    is_stale = result.is_stale
    if settings.tandem_mode == "snapshot":
        # Известный сбой синхронизации или устаревание снимка > 24 часов переводит ответ в stale.
        sync_status_store = getattr(request.app.state, "schedule_source_status", None)
        sync_status = await sync_status_store.load() if sync_status_store is not None else None
        is_stale = is_stale or bool(sync_status and sync_status.get("last_error"))
        if not is_stale:
            data_as_of = result.schedule.data_as_of
            if data_as_of is None and sync_status is not None:
                raw_as_of = sync_status.get("data_as_of") or sync_status.get("last_success_at")
                if raw_as_of:
                    try:
                        parsed = datetime.fromisoformat(raw_as_of)
                        if parsed.utcoffset() is not None:
                            data_as_of = parsed
                    except ValueError:
                        data_as_of = None
            if data_as_of is None:
                status_repo = getattr(request.app.state, "schedule_status_repository", None)
                if status_repo is not None:
                    try:
                        async with asyncio.timeout(settings.schedule_source_timeout_seconds):
                            data_as_of = await status_repo.read_publication_time()
                    except Exception:
                        data_as_of = None
            if data_as_of is not None:
                if data_as_of.tzinfo is None:
                    data_as_of = data_as_of.replace(tzinfo=UTC)
                is_stale = is_stale or (datetime.now(UTC) - data_as_of > timedelta(hours=24))
    response.headers["X-Data-Stale"] = "true" if is_stale else "false"


_ENTRY_RESPONSES: dict[int | str, dict[str, Any]] = {
    code: _SCHEDULE_ERRORS[code] for code in (400, 401, 403, 503)
}
_ENTRY_RESPONSES.update(
    {
        200: {
            "headers": {
                "Cache-Control": {"schema": {"type": "string"}},
                "X-Data-Stale": {"schema": {"type": "string", "enum": ["true", "false"]}},
            }
        },
        404: {
            "description": "Занятие не найдено",
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        },
    }
)


@router.get(
    "/entries/{entry_id}",
    response_model=ScheduleEntry,
    operation_id="getScheduleEntry",
    summary="Карточка занятия",
    description="entry_id — идентификатор занятия в источнике, передаётся как есть.",
    response_description="Занятие",
    responses=_ENTRY_RESPONSES,
)
async def get_schedule_entry(
    request: Request,
    response: Response,
    entry_id: Annotated[str, Path(min_length=1, max_length=64)],
    user: Annotated[
        User, Depends(require_roles("student", "teacher", "curator", "parent", "methodist", "admin"))
    ],
    service: Annotated[ScheduleService | None, Depends(get_schedule_service)],
) -> ScheduleEntry | Response:
    """Получить карточку занятия по исходному ID или вернуть 404 при его отсутствии."""
    if not unrestricted(user) and not (
        user.schedule_group_ids or user.schedule_teacher_id or user.schedule_child_ids
    ):
        raise ApiError(403, "insufficient_scope", "Нет подтверждённой области расписания")
    if service is None:
        raise ApiError(503, "schedule_source_unavailable", "Источник расписания ещё не подключён")
    result = await service.read_entry(
        entry_id,
        user=None if unrestricted(user) else user,
        snapshots=request.app.state.schedule_snapshots,
        breaker=request.app.state.schedule_breaker,
    )
    if not unrestricted(user):
        permitted = bool(result.schedule.items and can_read_entry(user, result.schedule.items[0]))
        if not permitted and result.schedule.items and "parent" in user.roles:
            day = result.schedule.items[0].date
            for child_id in user.schedule_child_ids:
                cursor = None
                seen: set[str] = set()
                for _ in range(100):
                    page = await service.read_schedule(
                        user_id=user.id,
                        roles=user.roles,
                        access_scope=service.access_scope,
                        date_from=day,
                        date_to=day,
                        student_id=child_id,
                        limit=200,
                        cursor=cursor,
                        snapshots=request.app.state.schedule_snapshots,
                        breaker=request.app.state.schedule_breaker,
                    )
                    permitted = any(
                        item.model_dump(exclude={"source"})
                        == result.schedule.items[0].model_dump(exclude={"source"})
                        for item in page.schedule.items
                    )
                    if result.schedule.data_as_of != page.schedule.data_as_of:
                        permitted = False
                    cursor = page.schedule.meta.next_cursor
                    if permitted or cursor is None:
                        break
                    if cursor in seen:
                        raise ApiError(503, "schedule_data_incomplete", "Повтор курсора расписания")
                    seen.add(cursor)
                if permitted:
                    break
        if not permitted:
            raise ApiError(403, "insufficient_scope", "Занятие вне разрешённой области")
    if not result.schedule.items:
        missing = problem_response(404, "not_found", "Занятие не найдено", trace_id=request.state.trace_id)
        # HTTP-кэш не должен сохранять отрицательный ответ после публикации Т2.
        missing.headers["Cache-Control"] = "no-store"
        return missing
    response.headers["Cache-Control"] = "no-store"
    await _set_freshness_header(request, response, result)
    return result.schedule.items[0]


@router.get(
    "/rooms/{room_id}/occupancy",
    response_model=RoomOccupancy,
    operation_id="getRoomOccupancy",
    summary="Занятость аудитории за день",
    description="Только чтение. Свободные пары — незанятые номера из диапазона 1–10 по данным снимка.",
    response_description="Интервалы занятости",
    responses=_SCHEDULE_ERRORS
    | {
        404: {
            "description": "Аудитория не найдена",
            "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
    },
)
async def get_room_occupancy(
    request: Request,
    response: Response,
    room_id: Annotated[str, Path(pattern=DICTIONARY_ID_PATTERN)],
    date_: Annotated[date, Query(alias="date")],
    _user: Annotated[User, Depends(require_roles("methodist", "admin"))],
    service: Annotated[ScheduleService | None, Depends(get_schedule_service)],
) -> RoomOccupancy:
    """Получить все занятые интервалы и дополнение номеров пар за один день."""
    if service is None:
        raise ApiError(503, "schedule_source_unavailable", "Источник расписания ещё не подключён")
    try:
        result = await service.read_occupancy(
            room_id,
            date_,
            snapshots=request.app.state.schedule_snapshots,
            breaker=request.app.state.schedule_breaker,
        )
    except ValueError as exc:
        raise ApiError(400, "validation_error", "Неверные параметры аудитории", detail=str(exc)) from exc
    await _set_freshness_header(request, response, result)
    response.headers["Cache-Control"] = "no-store"
    busy = [RoomBusyInterval(**item.model_dump()) for item in result.schedule.items]
    occupied = {item.pair_number for item in busy}
    return RoomOccupancy(
        date=date_, busy=busy, free_pairs=[pair for pair in range(1, 11) if pair not in occupied]
    )


_BELL_RESPONSES: dict[int | str, dict[str, Any]] = {code: _SCHEDULE_ERRORS[code] for code in (401, 403, 503)}
_BELL_RESPONSES[200] = {
    "headers": {
        "Cache-Control": {"schema": {"type": "string"}},
        "X-Data-Stale": {"schema": {"type": "string", "enum": ["true", "false"]}},
    }
}


@router.get(
    "/bell-schedules",
    response_model=list[BellSchedule],
    operation_id="listBellSchedules",
    summary="Звонковое расписание",
    description="Уникальные интервалы пар из загруженного расписания ЛКС, без выдуманных пропущенных пар.",
    response_description="Список звонковых расписаний",
    responses=_BELL_RESPONSES,
)
async def list_bell_schedules(
    request: Request,
    response: Response,
    _user: Annotated[User, Depends(require_roles("methodist", "admin"))],
    service: Annotated[BellScheduleService | None, Depends(get_bell_schedule_service)],
) -> list[BellSchedule]:
    """Получить подтверждённое время пар из общего снимка с кэшированием."""
    if service is None:
        raise ApiError(503, "schedule_source_unavailable", "Источник времени пар ещё не подключён")
    result = await service.read()
    await _set_freshness_header(
        request,
        response,
        ScheduleReadResult(
            schedule=ScheduleList(data_as_of=result.data_as_of),
            is_stale=result.is_stale,
        ),
    )
    response.headers["Cache-Control"] = "no-store"
    return result.schedules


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
async def get_source_status(
    request: Request,
    response: Response,
    _credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_optional_bearer)] = None,
) -> SourceStatus:
    """Получить последнее известное состояние источника расписания."""
    response.headers["Cache-Control"] = "no-store"
    status_store = getattr(request.app.state, "schedule_source_status", None)
    fields: dict[str, str] | None = await status_store.load() if status_store is not None else None
    now = datetime.now(UTC)

    status_repo = getattr(request.app.state, "schedule_status_repository", None)
    if settings.tandem_mode == "snapshot" and status_repo is not None:
        return await read_snapshot_source_status(status_repo, fields, now=now)

    if fields is None:
        return SourceStatus.from_stored_fields({}, now=now)

    return SourceStatus.from_stored_fields(fields, now=now)
