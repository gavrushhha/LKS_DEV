"""Загрузка ограниченного снимка расписания в БД ЛКС."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Uuid, bindparam, insert, select, text
from sqlalchemy.dialects.postgresql import Insert as PostgresInsert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore
from app.events.outbox import publish
from app.events.types import SCHEDULE_SYNC_COMPLETED
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.source.tandem.mapping import (
    map_academic_group_links,
    map_schedule_core,
    map_schedule_links,
    map_week_parity,
)
from app.source.tandem.schedule_reader import FilterKind, TandemScheduleReader

_LIMIT = 200
_last_started_at: datetime | None = None
logger = get_logger(__name__)


class IncompleteSnapshotError(ValueError):
    """Объём ответа не позволяет доказать полноту снимка."""


def _next_started_at(started_at: datetime | None = None) -> datetime:
    """Гарантировать монотонный рост автогенерируемого started_at между последовательными запусками."""
    global _last_started_at
    if started_at is not None:
        return _normalize_utc(started_at)
    now = datetime.now(UTC)
    if _last_started_at is not None and now <= _last_started_at:
        now = _last_started_at + timedelta(microseconds=1)
    _last_started_at = now
    return now


def _resolve_snapshot_schema(bind: Any | None = None) -> str:
    """Определить целевую PostgreSQL-схему таблиц снимков из schema_translate_map или настроек."""
    schema: str | None = None
    if bind is not None:
        get_options = getattr(bind, "get_execution_options", None)
        options = get_options() if callable(get_options) else getattr(bind, "_execution_options", {})
        if isinstance(options, dict):
            translate_map = options.get("schema_translate_map")
            if isinstance(translate_map, dict):
                mapped = translate_map.get("education")
                if isinstance(mapped, str):
                    schema = mapped
    if schema is None:
        schema = settings.schedule_db_schema
    if schema not in ("education", "public"):
        raise ValueError("Некорректная схема таблиц расписания")
    return schema


def _normalize_utc(value: datetime) -> datetime:
    """Привести наивное время к UTC для безопасного сравнения."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _is_newer_snapshot(current: ScheduleSnapshot | None, candidate: ScheduleSnapshot) -> bool:
    """Проверить, что публикуемый снимок новее текущего активного снимка."""
    if current is None:
        return True
    return (_normalize_utc(current.started_at), str(current.id)) < (
        _normalize_utc(candidate.started_at),
        str(candidate.id),
    )


def _build_pg_active_upsert(
    scope: str, snapshot: ScheduleSnapshot, *, bind: Any | None = None
) -> PostgresInsert:
    """Сформировать PostgreSQL upsert активного указателя без отката к более старому снимку."""
    schema = _resolve_snapshot_schema(bind)
    # Текстовый EXISTS избегает потери префикса схемы в FROM внутри on_conflict_do_update у SQLAlchemy.
    newer_than_active = text(
        f"EXISTS (SELECT 1 FROM {schema}.schedule_snapshot ss "  # noqa: S608
        f"WHERE ss.id = {schema}.active_schedule_snapshot.snapshot_id "
        "AND (ss.started_at, ss.id) < (:candidate_started_at, :candidate_snapshot_id))"
    ).bindparams(
        bindparam("candidate_started_at", value=snapshot.started_at, type_=DateTime(timezone=True)),
        bindparam("candidate_snapshot_id", value=snapshot.id, type_=Uuid(as_uuid=True)),
    )
    stmt = postgres_insert(ActiveScheduleSnapshot).values(scope=scope, snapshot_id=snapshot.id)
    return stmt.on_conflict_do_update(
        index_elements=["scope"],
        set_={"snapshot_id": snapshot.id},
        where=newer_than_active,
    )


def _write_snapshot(
    session: Session,
    scope: str,
    entries: list[SnapshotScheduleEntry],
    links: list[tuple[str, str, str]] | None = None,
    started_at: datetime | None = None,
) -> str:
    """Записать снимок и переключить указатель внутри транзакции вызывающего кода."""
    snapshot_id = uuid4()
    effective_started_at = _next_started_at(started_at)
    session.add(
        ScheduleSnapshot(id=snapshot_id, scope=scope, status="loading", started_at=effective_started_at)
    )
    session.flush()
    for entry in entries:
        entry.snapshot_id = snapshot_id
    session.add_all(entries)
    session.flush()
    for entry_id, kind, related_id in links or []:
        if kind == "teacher":
            session.add(
                SnapshotEntryTeacher(snapshot_id=snapshot_id, entry_id=entry_id, teacher_id=related_id)
            )
        elif kind == "room":
            session.add(SnapshotEntryRoom(snapshot_id=snapshot_id, entry_id=entry_id, room_id=related_id))
        elif kind == "study_group":
            session.add(
                SnapshotEntryStudyGroup(snapshot_id=snapshot_id, entry_id=entry_id, study_group_id=related_id)
            )
        elif kind == "academic_group":
            session.add(
                SnapshotEntryAcademicGroup(snapshot_id=snapshot_id, entry_id=entry_id, group_id=related_id)
            )
        elif kind == "discipline":
            session.add(
                SnapshotEntryDiscipline(snapshot_id=snapshot_id, entry_id=entry_id, discipline_id=related_id)
            )
        else:
            raise ValueError("Неизвестный тип связи занятия")
    session.flush()
    snapshot = session.get(ScheduleSnapshot, snapshot_id)
    assert snapshot is not None
    snapshot.status = "ready"
    snapshot.completed_at = datetime.now(UTC)
    bind = session.get_bind()
    if bind.dialect.name == "postgresql":
        session.execute(_build_pg_active_upsert(scope, snapshot, bind=bind))
    else:
        active = session.get(ActiveScheduleSnapshot, scope)
        if active is None:
            session.add(ActiveScheduleSnapshot(scope=scope, snapshot_id=snapshot_id))
        else:
            current = session.get(ScheduleSnapshot, active.snapshot_id)
            if _is_newer_snapshot(current, snapshot):
                active.snapshot_id = snapshot_id
    session.flush()
    return str(snapshot_id)


def _entry(row: dict[str, Any], fetched_at: datetime) -> SnapshotScheduleEntry:
    """Проверить и перенести подтверждённые поля одной строки источника."""
    core = map_schedule_core(row, fetched_at)
    values = [row[name] for name in ("activity_p", "place_p", "pps_p", "students_p")]
    if any(value is not None and not isinstance(value, str) for value in values):
        raise ValueError("Текстовое поле занятия не помещается в локальную таблицу")
    if core.updated_at is not None and core.updated_at.utcoffset() is not None:
        raise ValueError("Время источника должно быть без часового пояса")
    return SnapshotScheduleEntry(
        source_id=core.id,
        lesson_date=core.date,
        pair_number=core.pair_number,
        week_parity=map_week_parity(row.get("week_alternation_codes")),
        lesson_type=core.lesson_type,
        start_minutes=row["starttime_p"],
        end_minutes=row["endtime_p"],
        activity=values[0],
        place=values[1],
        teachers=values[2],
        groups=values[3],
        source_updated_at=core.updated_at,
    )


async def _fetch_complete_range(
    reader: TandemScheduleReader, kind: FilterKind, source_id: int, date_from: date, date_to: date
) -> list[dict[str, Any]]:
    """Получить весь период, разбивая его при достижении лимита источника."""
    rows = await reader.fetch(kind, source_id, date_from, date_to, limit=_LIMIT)
    if len(rows) < _LIMIT:
        return rows
    if date_from == date_to:
        raise IncompleteSnapshotError("За один день достигнут лимит источника: снимок неполон")
    midpoint = date_from + timedelta(days=(date_to - date_from).days // 2)
    left = await _fetch_complete_range(reader, kind, source_id, date_from, midpoint)
    right = await _fetch_complete_range(reader, kind, source_id, midpoint + timedelta(days=1), date_to)
    return left + right


async def sync_schedule_snapshot(
    reader: TandemScheduleReader,
    session: AsyncSession,
    kind: FilterKind,
    source_id: int,
    date_from: date,
    date_to: date,
    *,
    cache: ScheduleCache | None = None,
) -> str:
    """Загрузить полную ограниченную выборку и атомарно заменить снимок данной области."""
    logger.info("schedule_snapshot_started", filter_kind=kind)
    started_at = _next_started_at()
    rows = await _fetch_complete_range(reader, kind, source_id, date_from, date_to)
    fetched_at = datetime.now(UTC)
    entries = [_entry(row, fetched_at) for row in rows]
    if any(not date_from <= entry.lesson_date <= date_to for entry in entries):
        raise ValueError("Источник вернул занятие за пределами запрошенного периода")
    if len({entry.source_id for entry in entries}) != len(entries):
        raise ValueError("Источник вернул повторяющийся идентификатор занятия")
    links: list[tuple[str, str, str]] = []
    for entry, row in zip(entries, rows, strict=True):
        links.extend(
            (entry.source_id, kind, related_id)
            for kind, related_id in (*map_schedule_links(row), *map_academic_group_links(row))
        )
    scope = f"{kind}:{source_id}:{date_from.isoformat()}:{date_to.isoformat()}"
    async with session.begin():
        snapshot_id = await session.run_sync(_write_snapshot, scope, entries, links, started_at)
        published = await session.scalar(
            select(ActiveScheduleSnapshot.snapshot_id).where(ActiveScheduleSnapshot.scope == scope)
        ) == UUID(snapshot_id)
        if published:
            await publish(
                session,
                SCHEDULE_SYNC_COMPLETED,
                snapshot_id,
                {
                    "mode": "snapshot",
                    "rows": len(entries),
                    "lag_seconds": max(0, int((datetime.now(UTC) - started_at).total_seconds())),
                },
            )
    if published and cache is not None:
        await cache.invalidate_all()
    logger.info("schedule_snapshot_synced", filter_kind=kind, entries_count=len(entries))
    return snapshot_id


async def sync_all_schedule_snapshot(
    reader: TandemScheduleReader,
    session: AsyncSession,
    date_from: date,
    date_to: date,
    *,
    cache: ScheduleCache | None = None,
    status_store: RedisScheduleSourceStatusStore | None = None,
) -> str:
    """Загрузить все занятия периода страницами и опубликовать полный снимок."""
    if date_to < date_from or (date_to - date_from).days >= settings.allowed_period_days:
        raise ValueError("Недопустимый период расписания")
    scope = f"all:{date_from.isoformat()}:{date_to.isoformat()}"
    snapshot_id = uuid4()
    async with session.begin():
        session.add(
            ScheduleSnapshot(id=snapshot_id, scope=scope, status="loading", started_at=_next_started_at())
        )

    cursor_date, cursor_id = date_from, 0
    link_models = {
        "teacher": (SnapshotEntryTeacher, "teacher_id"),
        "room": (SnapshotEntryRoom, "room_id"),
        "study_group": (SnapshotEntryStudyGroup, "study_group_id"),
        "academic_group": (SnapshotEntryAcademicGroup, "group_id"),
        "discipline": (SnapshotEntryDiscipline, "discipline_id"),
    }
    rows_count = 0
    buffered_entries: list[dict[str, Any]] = []
    buffered_links: dict[str, list[dict[str, Any]]] = {kind: [] for kind in link_models}

    async def save_buffer() -> None:
        if not buffered_entries:
            return
        async with session.begin():
            await session.execute(insert(SnapshotScheduleEntry), buffered_entries)
            for kind, values in buffered_links.items():
                if values:
                    await session.execute(insert(link_models[kind][0]), values)
        logger.info("schedule_snapshot_page_saved", entries_count=len(buffered_entries))
        buffered_entries.clear()
        for values in buffered_links.values():
            values.clear()

    try:
        source_marker: str | None = None
        while True:
            rows, marker = await reader.fetch_all_consistent_page(
                date_from, date_to, after_date=cursor_date, after_id=cursor_id
            )
            if source_marker is not None and marker != source_marker:
                raise ValueError("Источник изменился во время загрузки; снимок не опубликован")
            source_marker = marker
            if not rows:
                await save_buffer()
                break
            items = [_entry(row, datetime.now(UTC)) for row in rows]
            rows_count += len(items)
            keys = [(item.lesson_date, int(item.source_id)) for item in items]
            if (
                len(rows) > _LIMIT
                or keys != sorted(set(keys))
                or keys[0] <= (cursor_date, cursor_id)
                or any(not date_from <= day <= date_to for day, _ in keys)
            ):
                raise ValueError("Источник вернул некорректную страницу расписания")
            entry_fields = (
                "source_id",
                "lesson_date",
                "pair_number",
                "week_parity",
                "lesson_type",
                "start_minutes",
                "end_minutes",
                "activity",
                "place",
                "teachers",
                "groups",
                "source_updated_at",
            )
            entry_values = [
                {"snapshot_id": snapshot_id, **{name: getattr(item, name) for name in entry_fields}}
                for item in items
            ]
            link_values: dict[str, list[dict[str, Any]]] = {kind: [] for kind in link_models}
            for item, row in zip(items, rows, strict=True):
                for kind, related_id in (*map_schedule_links(row), *map_academic_group_links(row)):
                    _, column = link_models[kind]
                    link_values[kind].append(
                        {"snapshot_id": snapshot_id, "entry_id": item.source_id, column: related_id}
                    )
            buffered_entries.extend(entry_values)
            for kind, values in link_values.items():
                buffered_links[kind].extend(values)
            cursor_date, cursor_id = keys[-1]
            if len(buffered_entries) >= 1000 or len(rows) < _LIMIT:
                await save_buffer()
            if len(rows) < _LIMIT:
                break

        async with session.begin():
            snapshot = await session.get(ScheduleSnapshot, snapshot_id)
            if snapshot is None:
                raise RuntimeError("Снимок не найден")
            snapshot.status = "ready"
            snapshot.completed_at = datetime.now(UTC)
            published_at = snapshot.completed_at
            bind = session.get_bind()
            if bind.dialect.name == "postgresql":
                await session.execute(_build_pg_active_upsert(scope, snapshot, bind=bind))
            else:
                active = await session.get(ActiveScheduleSnapshot, scope)
                if active is None:
                    session.add(ActiveScheduleSnapshot(scope=scope, snapshot_id=snapshot_id))
                else:
                    current = await session.get(ScheduleSnapshot, active.snapshot_id)
                    if _is_newer_snapshot(current, snapshot):
                        active.snapshot_id = snapshot_id
            await session.flush()
            published = (
                await session.scalar(
                    select(ActiveScheduleSnapshot.snapshot_id).where(ActiveScheduleSnapshot.scope == scope)
                )
                == snapshot_id
            )
            if published:
                await publish(
                    session,
                    SCHEDULE_SYNC_COMPLETED,
                    str(snapshot_id),
                    {
                        "mode": "snapshot",
                        "rows": rows_count,
                        "lag_seconds": max(
                            0, int((published_at - _normalize_utc(snapshot.started_at)).total_seconds())
                        ),
                    },
                )
    except BaseException:

        async def _mark_failed() -> None:
            if hasattr(session, "in_transaction") and session.in_transaction():
                await session.rollback()
            async with session.begin():
                failed_snapshot = await session.get(ScheduleSnapshot, snapshot_id)
                if failed_snapshot is not None:
                    failed_snapshot.status = "failed"

        try:
            await asyncio.shield(_mark_failed())
        except BaseException as status_error:
            logger.warning("snapshot_failure_status_unavailable", error_type=type(status_error).__name__)
        raise
    # Redis вызывается после commit и вне обработчика ошибки загрузки снимка.
    if published and status_store is not None:
        await status_store.record_success(published_at, data_as_of=published_at)
    if published and cache is not None:
        await cache.invalidate_all()
    return str(snapshot_id)
