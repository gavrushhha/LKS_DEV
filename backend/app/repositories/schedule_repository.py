"""Выборки расписания из опубликованных снимков Т2 в БД ЛКС."""

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.core.deps import User
from app.core.errors import ApiError
from app.core.schedule_sort import DEFAULT_SCHEDULE_SORT, parse_schedule_sort
from app.models.schedule_dictionary import ScheduleRoom
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryRoom,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.services.snapshot_read import SnapshotEntryLink, read_snapshot_links

_MISSING_PAIR = 1_000_000


@dataclass(frozen=True)
class ScheduleSnapshotPage:
    """Страница покрывающих готовых снимков с подтверждёнными связями Т2."""

    snapshot_id: UUID
    completed_at: datetime
    entries: tuple[SnapshotScheduleEntry, ...]
    links: tuple[SnapshotEntryLink, ...]
    next_position: tuple[date, int, str] | None
    snapshot_ids: tuple[UUID, ...] = ()
    links_by_snapshot_entry: tuple[tuple[UUID, SnapshotEntryLink], ...] = ()
    coverage: str | None = None


def _parse_scope_bounds(scope: str, filters: dict[str, str | None]) -> tuple[str, date, date] | None:
    """Извлечь тип области и границы периода, если снимок подходит под фильтры."""
    parts = scope.split(":")
    if len(parts) == 3 and parts[0] == "all":
        if filters["student"] is not None:
            # Т2 пока не сохраняет членство студентов: общая выборка не заменяет личную.
            return None
        kind = "all"
        start, end = parts[1:]
    elif len(parts) == 4 and parts[0] in filters and filters[parts[0]] == parts[1]:
        if filters["student"] is not None and parts[0] != "student":
            return None
        kind = parts[0]
        start, end = parts[2:]
    else:
        return None
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return None
    return (kind, first, last) if first <= last else None


def _select_covering_snapshots(
    snapshots: list[ScheduleSnapshot],
    date_from: date,
    date_to: date,
    filters: dict[str, str | None],
) -> tuple[tuple[ScheduleSnapshot, date, date], ...] | None:
    """Выбрать самый новый подходящий снимок для каждого дня периода."""
    candidates = []
    for candidate in snapshots:
        parsed = _parse_scope_bounds(candidate.scope, filters)
        if parsed is not None and parsed[1] <= date_to and parsed[2] >= date_from:
            candidates.append((candidate, parsed[1], parsed[2]))

    slices: list[tuple[ScheduleSnapshot, date, date]] = []
    for offset in range((date_to - date_from).days + 1):
        day = date_from + timedelta(days=offset)
        snapshot = next((snap for snap, first, last in candidates if first <= day <= last), None)
        if snapshot is None:
            return None
        if slices and slices[-1][0].id == snapshot.id:
            slices[-1] = (snapshot, slices[-1][1], day)
        else:
            slices.append((snapshot, day, day))
    return tuple(slices)


def _coverage_signature(slices: tuple[tuple[ScheduleSnapshot, date, date], ...]) -> str:
    """Связать курсор с точным набором версий и их границами."""
    payload = "\n".join(f"{snap.id}:{first.isoformat()}:{last.isoformat()}" for snap, first, last in slices)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _adds_coverage(first: date, last: date, covered: list[tuple[date, date]]) -> bool:
    """Определить, есть ли дни, не перекрытые объединением более новых снимков."""
    next_day = first.toordinal()
    last_day = last.toordinal()
    for start, end in sorted(covered):
        if next_day <= last_day and start.toordinal() > next_day:
            return True
        next_day = max(next_day, end.toordinal() + 1)
        if next_day > last_day:
            return False
    return next_day <= last_day


class ScheduleRepository:
    """Чтение снимков и связей Т2 без изменения опубликованных данных."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        room_sessions: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        """Принять фабрики сессий расписания и справочника аудиторий."""
        self._sessions = sessions
        self._room_sessions = room_sessions if room_sessions is not None else sessions

    async def room_exists(self, room_id: str) -> bool:
        """Проверить идентификатор по локальному справочнику аудиторий Т2."""
        async with self._room_sessions() as session:
            rooms = await session.scalars(
                select(ScheduleRoom.source_id).where(ScheduleRoom.source_id == room_id)
            )
            return rooms.first() is not None

    async def read_bell_pairs(self) -> tuple[list[tuple[int | None, int | None, int | None]], datetime]:
        """Прочитать уникальное время пар из активных общих снимков без старых перекрытий."""
        async with self._sessions() as session:
            snapshots = await self._active_snapshots(session)
            bounds = []
            for snapshot in snapshots:
                parsed = _parse_scope_bounds(
                    snapshot.scope, {"group": None, "teacher": None, "room": None, "student": None}
                )
                if parsed is not None:
                    bounds.append((snapshot, parsed[1], parsed[2]))
            if not bounds:
                raise ApiError(503, "schedule_snapshot_missing", "Нет опубликованного общего расписания")
            conditions = []
            covered: list[tuple[date, date]] = []
            publications: list[datetime] = []
            for snapshot, first, last in bounds:
                if not _adds_coverage(first, last, covered):
                    continue
                assert snapshot.completed_at is not None
                publications.append(snapshot.completed_at)
                conditions.append(
                    and_(
                        SnapshotScheduleEntry.snapshot_id == snapshot.id,
                        SnapshotScheduleEntry.lesson_date.between(first, last),
                        *(~SnapshotScheduleEntry.lesson_date.between(a, b) for a, b in covered),
                    )
                )
                covered.append((first, last))
            rows = (
                await session.execute(
                    select(
                        SnapshotScheduleEntry.pair_number,
                        SnapshotScheduleEntry.start_minutes,
                        SnapshotScheduleEntry.end_minutes,
                    )
                    .where(or_(*conditions))
                    .distinct()
                )
            ).all()
            return [(row[0], row[1], row[2]) for row in rows], min(publications)

    async def _active_snapshots(self, session: AsyncSession) -> list[ScheduleSnapshot]:
        return list(
            (
                await session.scalars(
                    select(ScheduleSnapshot)
                    .join(
                        ActiveScheduleSnapshot,
                        (ActiveScheduleSnapshot.snapshot_id == ScheduleSnapshot.id)
                        & (ActiveScheduleSnapshot.scope == ScheduleSnapshot.scope),
                    )
                    .where(ScheduleSnapshot.status == "ready", ScheduleSnapshot.completed_at.is_not(None))
                    .order_by(ScheduleSnapshot.started_at.desc(), ScheduleSnapshot.id.desc())
                )
            ).all()
        )

    async def _read_parent_entry(
        self,
        session: AsyncSession,
        entry_id: str,
        personal: list[tuple[ScheduleSnapshot, str, date, date]],
    ) -> ScheduleSnapshotPage:
        """Получить карточку из актуального личного снимка любого подтверждённого ребёнка."""
        covered: dict[str, list[tuple[date, date]]] = {}
        conditions = []
        for snapshot, child_id, first, last in personal:
            newer_ranges = covered.setdefault(child_id, [])
            conditions.append(
                and_(
                    SnapshotScheduleEntry.snapshot_id == snapshot.id,
                    SnapshotScheduleEntry.lesson_date.between(first, last),
                    *(~SnapshotScheduleEntry.lesson_date.between(a, b) for a, b in newer_ranges),
                )
            )
            newer_ranges.append((first, last))

        rows = await session.scalars(
            select(SnapshotScheduleEntry)
            .join(ScheduleSnapshot, ScheduleSnapshot.id == SnapshotScheduleEntry.snapshot_id)
            .where(SnapshotScheduleEntry.source_id == entry_id, or_(*conditions))
            .order_by(ScheduleSnapshot.started_at.desc(), ScheduleSnapshot.id.desc())
            .limit(1)
        )
        row = rows.first()
        snapshot = next(
            (item for item, _, _, _ in personal if row is not None and item.id == row.snapshot_id),
            personal[0][0],
        )
        assert snapshot.completed_at is not None
        links = await read_snapshot_links(session, snapshot.id, entry_ids=[entry_id]) if row else ()
        return ScheduleSnapshotPage(
            snapshot.id, snapshot.completed_at, (row,) if row else (), links, None, (snapshot.id,)
        )

    async def read_entry(self, entry_id: str, *, user: User | None = None) -> ScheduleSnapshotPage | None:
        """Найти исходный ID в опубликованных снимках, не возвращая удалённую старую версию."""
        async with self._sessions() as session:
            snapshots = await self._active_snapshots(session)
            # Проверяем область публикации так же, как при чтении списка.
            bounds = {}
            for snapshot in snapshots:
                parts = snapshot.scope.split(":")
                filters: dict[str, str | None] = dict.fromkeys(("group", "teacher", "room", "student"))
                if len(parts) == 4 and parts[0] in filters:
                    filters[parts[0]] = parts[1]
                parsed = _parse_scope_bounds(snapshot.scope, filters)
                if parsed is not None:
                    bounds[snapshot.id] = parsed
            snapshots = [snapshot for snapshot in snapshots if snapshot.id in bounds]
            if not snapshots:
                return None
            if user is not None and "parent" in user.roles and user.schedule_child_ids:
                personal = [
                    (snapshot, snapshot.scope.split(":")[1], first, last)
                    for snapshot in snapshots
                    for kind, first, last in (bounds[snapshot.id],)
                    if kind == "student" and snapshot.scope.split(":")[1] in user.schedule_child_ids
                ]
                parent_page = await self._read_parent_entry(session, entry_id, personal) if personal else None
                if parent_page is not None and parent_page.entries:
                    return parent_page
                if not {"student", "curator", "teacher"}.intersection(user.roles):
                    return parent_page
            if user is not None:
                # Общий поиск по группам/преподавателю не зависит от чужих личных снимков.
                snapshots = [snapshot for snapshot in snapshots if bounds[snapshot.id][0] != "student"]
                if not snapshots:
                    return None
            candidate = (
                select(SnapshotScheduleEntry.snapshot_id, SnapshotScheduleEntry.source_id)
                .join(ScheduleSnapshot, ScheduleSnapshot.id == SnapshotScheduleEntry.snapshot_id)
                .where(
                    SnapshotScheduleEntry.source_id == entry_id,
                    or_(
                        *(
                            and_(
                                SnapshotScheduleEntry.snapshot_id == snapshot.id,
                                SnapshotScheduleEntry.lesson_date.between(
                                    bounds[snapshot.id][1], bounds[snapshot.id][2]
                                ),
                            )
                            for snapshot in snapshots
                        )
                    ),
                )
                .order_by(ScheduleSnapshot.started_at.desc(), ScheduleSnapshot.id.desc())
                .limit(1)
            ).subquery()
            query = select(SnapshotScheduleEntry).join(
                candidate,
                (candidate.c.snapshot_id == SnapshotScheduleEntry.snapshot_id)
                & (candidate.c.source_id == SnapshotScheduleEntry.source_id),
            )
            if user is not None:
                permitted: list[ColumnElement[bool]] = []
                if {"student", "curator"}.intersection(user.roles) and user.schedule_group_ids:
                    permitted.append(
                        select(SnapshotEntryAcademicGroup.entry_id)
                        .where(
                            SnapshotEntryAcademicGroup.snapshot_id == SnapshotScheduleEntry.snapshot_id,
                            SnapshotEntryAcademicGroup.entry_id == SnapshotScheduleEntry.source_id,
                            SnapshotEntryAcademicGroup.group_id.in_(user.schedule_group_ids),
                        )
                        .exists()
                    )
                if "teacher" in user.roles and user.schedule_teacher_id:
                    permitted.append(
                        select(SnapshotEntryTeacher.entry_id)
                        .where(
                            SnapshotEntryTeacher.snapshot_id == SnapshotScheduleEntry.snapshot_id,
                            SnapshotEntryTeacher.entry_id == SnapshotScheduleEntry.source_id,
                            SnapshotEntryTeacher.teacher_id == user.schedule_teacher_id,
                        )
                        .exists()
                    )
                if not permitted:
                    raise ApiError(403, "insufficient_scope", "Нет подтверждённой области расписания")
                query = query.where(or_(*permitted))
            rows = (await session.scalars(query)).all()
            current = snapshots[0]
            entries: tuple[SnapshotScheduleEntry, ...] = ()
            links: tuple[SnapshotEntryLink, ...] = ()
            if rows:
                row = rows[0]
                links = await read_snapshot_links(session, row.snapshot_id, entry_ids=[entry_id])
                kinds = {"group": "academic_group", "teacher": "teacher", "room": "room"}
                for snapshot in snapshots:
                    current = snapshot
                    if snapshot.id == row.snapshot_id:
                        entries = (row,)
                        break
                    kind, first, last = bounds[snapshot.id]
                    if not first <= row.lesson_date <= last:
                        continue
                    parts = snapshot.scope.split(":")
                    if kind == "all" or any(
                        link.kind == kinds.get(kind) and link.source_id == parts[1] for link in links
                    ):
                        # Более свежая полная выборка этой области уже не содержит занятие.
                        links = ()
                        break
            assert current.completed_at is not None
            return ScheduleSnapshotPage(current.id, current.completed_at, entries, links, None, (current.id,))

    async def read_publication_time(self) -> datetime | None:
        """Получить время публикации самого нового активного общего снимка all."""
        async with self._sessions() as session:
            return await session.scalar(
                select(ScheduleSnapshot.completed_at)
                .join(
                    ActiveScheduleSnapshot,
                    (ActiveScheduleSnapshot.snapshot_id == ScheduleSnapshot.id)
                    & (ActiveScheduleSnapshot.scope == ScheduleSnapshot.scope),
                )
                .where(
                    ScheduleSnapshot.scope.like("all:%"),
                    ScheduleSnapshot.status == "ready",
                    ScheduleSnapshot.completed_at.is_not(None),
                )
                .order_by(ScheduleSnapshot.started_at.desc(), ScheduleSnapshot.id.desc())
                .limit(1)
            )

    async def read_page(
        self,
        *,
        date_from: date,
        date_to: date,
        group_id: str | None,
        teacher_id: str | None,
        room_id: str | None,
        student_id: str | None,
        lesson_type: str | None,
        limit: int,
        expected_snapshot_id: UUID | None = None,
        expected_snapshot_ids: tuple[UUID, ...] | None = None,
        expected_coverage: str | None = None,
        after: tuple[date, int, str] | tuple[date, str] | None = None,
        sort: str = DEFAULT_SCHEDULE_SORT,
    ) -> ScheduleSnapshotPage | None:
        """Прочитать страницу с фильтрами до пагинации из покрывающих снимков."""
        filters = {"group": group_id, "teacher": teacher_id, "room": room_id, "student": student_id}
        async with self._sessions() as session:
            snapshots = await self._active_snapshots(session)
            covering_slices = _select_covering_snapshots(snapshots, date_from, date_to, filters)
            if covering_slices is None:
                if expected_coverage is not None or expected_snapshot_id is not None or expected_snapshot_ids:
                    raise ApiError(
                        409, "schedule_snapshot_changed", "Расписание обновилось; начните с первой страницы"
                    )
                return None
            covering_by_id = {snap.id: snap for snap, _, _ in covering_slices}
            covering = tuple(covering_by_id.values())
            covering_ids = tuple(covering_by_id)
            coverage = _coverage_signature(covering_slices)
            expected_ids = (
                expected_snapshot_ids
                if expected_snapshot_ids is not None
                else ((expected_snapshot_id,) if expected_snapshot_id is not None else None)
            )
            changed = (
                coverage != expected_coverage
                if expected_coverage is not None
                else expected_ids is not None and covering_ids != expected_ids
            )
            if changed:
                raise ApiError(
                    409, "schedule_snapshot_changed", "Расписание обновилось; начните с первой страницы"
                )
            slice_conditions = [
                and_(
                    SnapshotScheduleEntry.snapshot_id == snap.id,
                    SnapshotScheduleEntry.lesson_date.between(slice_start, slice_end),
                )
                for snap, slice_start, slice_end in covering_slices
            ]
            query = select(SnapshotScheduleEntry).where(or_(*slice_conditions))
            for value, model, column in (
                (group_id, SnapshotEntryAcademicGroup, SnapshotEntryAcademicGroup.group_id),
                (teacher_id, SnapshotEntryTeacher, SnapshotEntryTeacher.teacher_id),
                (room_id, SnapshotEntryRoom, SnapshotEntryRoom.room_id),
            ):
                if value is not None:
                    query = query.where(
                        select(model.entry_id)
                        .where(
                            model.snapshot_id == SnapshotScheduleEntry.snapshot_id,
                            model.entry_id == SnapshotScheduleEntry.source_id,
                            column == value,
                        )
                        .exists()
                    )
            if lesson_type is not None:
                query = query.where(SnapshotScheduleEntry.lesson_type == lesson_type)
            pair_order = func.coalesce(SnapshotScheduleEntry.pair_number, _MISSING_PAIR)
            columns: dict[str, Any] = {
                "date": SnapshotScheduleEntry.lesson_date,
                "pair_number": pair_order,
                "id": SnapshotScheduleEntry.source_id,
            }
            ordering = (*parse_schedule_sort(sort), ("id", False))
            if after is not None:
                if len(after) == 2:
                    query = query.where(
                        tuple_(SnapshotScheduleEntry.lesson_date, SnapshotScheduleEntry.source_id) > after
                    )
                else:
                    values = {"date": after[0], "pair_number": after[1], "id": after[2]}
                    conditions: list[ColumnElement[bool]] = []
                    equals: list[ColumnElement[bool]] = []
                    for field, descending in ordering:
                        sort_column, sort_value = columns[field], values[field]
                        comparison = sort_column < sort_value if descending else sort_column > sort_value
                        conditions.append(and_(*equals, comparison))
                        equals.append(sort_column == sort_value)
                    query = query.where(or_(*conditions))
            rows = tuple(
                (
                    await session.scalars(
                        query.order_by(
                            *(
                                columns[field].desc() if descending else columns[field].asc()
                                for field, descending in ordering
                            )
                        ).limit(limit + 1)
                    )
                ).all()
            )
            entries = rows[:limit]
            next_position = (
                (
                    entries[-1].lesson_date,
                    entries[-1].pair_number if entries[-1].pair_number is not None else _MISSING_PAIR,
                    entries[-1].source_id,
                )
                if len(rows) > limit
                else None
            )
            all_links: list[SnapshotEntryLink] = []
            scoped_links: list[tuple[UUID, SnapshotEntryLink]] = []
            for snap in covering:
                snap_entry_ids = [entry.source_id for entry in entries if entry.snapshot_id == snap.id]
                if snap_entry_ids:
                    snap_links = await read_snapshot_links(session, snap.id, entry_ids=snap_entry_ids)
                    all_links.extend(snap_links)
                    scoped_links.extend((snap.id, link) for link in snap_links)
            completed_times = [s.completed_at for s in covering if s.completed_at is not None]
            assert completed_times
            return ScheduleSnapshotPage(
                covering[0].id,
                min(completed_times),
                entries,
                tuple(all_links),
                next_position,
                covering_ids,
                tuple(scoped_links),
                coverage,
            )
