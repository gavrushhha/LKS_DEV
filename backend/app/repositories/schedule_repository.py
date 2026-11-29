"""Выборки расписания из опубликованных снимков Т2 в БД ЛКС."""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ApiError
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryRoom,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.services.snapshot_read import SnapshotEntryLink, read_snapshot_links


@dataclass(frozen=True)
class ScheduleSnapshotPage:
    """Страница одного готового снимка с подтверждёнными связями Т2."""

    snapshot_id: UUID
    completed_at: datetime
    entries: tuple[SnapshotScheduleEntry, ...]
    links: tuple[SnapshotEntryLink, ...]
    next_position: tuple[date, str] | None


def _covers_request(scope: str, date_from: date, date_to: date, filters: dict[str, str | None]) -> bool:
    """Проверить покрытие всего периода и принадлежность области нужным фильтрам."""
    parts = scope.split(":")
    if len(parts) == 3 and parts[0] == "all":
        if filters["student"] is not None:
            # Т2 пока не сохраняет членство студентов: общая выборка не заменяет личную.
            return False
        start, end = parts[1:]
    elif len(parts) == 4 and parts[0] in filters and filters[parts[0]] == parts[1]:
        if filters["student"] is not None and parts[0] != "student":
            return False
        start, end = parts[2:]
    else:
        return False
    try:
        return date.fromisoformat(start) <= date_from <= date_to <= date.fromisoformat(end)
    except ValueError:
        return False


class ScheduleRepository:
    """Чтение снимков и связей Т2 без изменения опубликованных данных."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Принять фабрику сессий общего пула БД ЛКС."""
        self._sessions = sessions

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
        after: tuple[date, str] | None = None,
    ) -> ScheduleSnapshotPage | None:
        """Прочитать страницу с фильтрами до пагинации из одного покрывающего снимка."""
        filters = {"group": group_id, "teacher": teacher_id, "room": room_id, "student": student_id}
        async with self._sessions() as session:
            snapshots = (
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
            snapshot = next(
                (s for s in snapshots if _covers_request(s.scope, date_from, date_to, filters)), None
            )
            if snapshot is None:
                return None
            if expected_snapshot_id is not None and snapshot.id != expected_snapshot_id:
                raise ApiError(
                    409, "schedule_snapshot_changed", "Расписание обновилось; начните с первой страницы"
                )
            query = select(SnapshotScheduleEntry).where(
                SnapshotScheduleEntry.snapshot_id == snapshot.id,
                SnapshotScheduleEntry.lesson_date.between(date_from, date_to),
            )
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
            if after is not None:
                query = query.where(
                    tuple_(SnapshotScheduleEntry.lesson_date, SnapshotScheduleEntry.source_id) > after
                )
            rows = tuple(
                (
                    await session.scalars(
                        query.order_by(
                            SnapshotScheduleEntry.lesson_date, SnapshotScheduleEntry.source_id
                        ).limit(limit + 1)
                    )
                ).all()
            )
            entries = rows[:limit]
            next_position = (entries[-1].lesson_date, entries[-1].source_id) if len(rows) > limit else None
            links = await read_snapshot_links(
                session, snapshot.id, entry_ids=[entry.source_id for entry in entries]
            )
            assert snapshot.completed_at is not None
            return ScheduleSnapshotPage(snapshot.id, snapshot.completed_at, entries, links, next_position)
