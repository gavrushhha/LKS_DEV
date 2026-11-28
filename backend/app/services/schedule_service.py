"""Чтение расписания из опубликованных снимков БД ЛКС."""

from datetime import date
from typing import Any

from sqlalchemy import Date, cast, exists, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.models.schedule_dictionary import ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryRoom,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.schemas.common import PageMeta, Ref
from app.schemas.schedule import ScheduleEntry, ScheduleList, SourceInfo
from app.source.tandem.mapping import minutes_to_time


class ScheduleService:
    """Читает опубликованные занятия по одному подтверждённому фильтру."""

    async def get_schedule(
        self,
        user: User,
        date_from: date,
        date_to: date,
        *,
        group_id: str | None = None,
        teacher_id: str | None = None,
        room_id: str | None = None,
        student_id: str | None = None,
        lesson_type: str | None = None,
        include_cancelled: bool = False,
        view: str = "flat",
        limit: int = 50,
        cursor: str | None = None,
    ) -> ScheduleList:
        """Возвращает страницу занятий из готовых снимков."""
        _ = user
        if date_to < date_from or (date_to - date_from).days >= settings.allowed_period_days:
            raise ApiError(400, "invalid_period", "Недопустимый период")
        filters: list[tuple[Any, str, str | None]] = [
            (SnapshotEntryAcademicGroup, "group_id", group_id),
            (SnapshotEntryTeacher, "teacher_id", teacher_id),
            (SnapshotEntryRoom, "room_id", room_id),
        ]
        selected = [(model, column, value) for model, column, value in filters if value is not None]
        if student_id is not None or lesson_type is not None or include_cancelled or view != "flat" or cursor:
            raise ApiError(501, "not_implemented", "Этот вариант запроса пока не поддерживается")
        if len(selected) != 1:
            raise ApiError(400, "invalid_filter", "Укажите один фильтр: группа, преподаватель или аудитория")
        model, column, value = selected[0]
        if not value or not value.isascii() or not value.isdecimal() or int(value) <= 0:
            raise ApiError(400, "invalid_filter", "Некорректный идентификатор фильтра")

        engine = create_async_engine(settings.lks_db_dsn.get_secret_value())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                scopes = (
                    (
                        await session.execute(
                            select(ActiveScheduleSnapshot.scope)
                            .join(ScheduleSnapshot, ScheduleSnapshot.id == ActiveScheduleSnapshot.snapshot_id)
                            .where(
                                ScheduleSnapshot.status == "ready", ScheduleSnapshot.completed_at.is_not(None)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                periods = []
                for scope in scopes:
                    parts = scope.split(":")
                    if len(parts) == 3 and parts[0] == "all":
                        try:
                            periods.append((date.fromisoformat(parts[1]), date.fromisoformat(parts[2])))
                        except ValueError:
                            continue
                covered = date_from
                for start, end in sorted(periods):
                    if start <= covered <= end:
                        from datetime import timedelta

                        covered = end + timedelta(days=1)
                if covered <= date_to:
                    raise ApiError(503, "snapshot_unavailable", "Нет полного снимка за выбранный период")
                newer_active = aliased(ActiveScheduleSnapshot)
                newer_snapshot = aliased(ScheduleSnapshot)
                newer_covering_snapshot = (
                    select(1)
                    .select_from(newer_active)
                    .join(newer_snapshot, newer_snapshot.id == newer_active.snapshot_id)
                    .where(
                        newer_active.scope.like("all:%"),
                        newer_snapshot.status == "ready",
                        newer_snapshot.completed_at > ScheduleSnapshot.completed_at,
                        SnapshotScheduleEntry.lesson_date
                        >= cast(func.split_part(newer_active.scope, ":", 2), Date),
                        SnapshotScheduleEntry.lesson_date
                        <= cast(func.split_part(newer_active.scope, ":", 3), Date),
                    )
                    .correlate(ScheduleSnapshot, SnapshotScheduleEntry)
                )
                ranked = (
                    select(
                        SnapshotScheduleEntry,
                        ScheduleSnapshot.completed_at.label("fetched_at"),
                        func.row_number()
                        .over(
                            partition_by=SnapshotScheduleEntry.source_id,
                            order_by=ScheduleSnapshot.completed_at.desc(),
                        )
                        .label("rank"),
                    )
                    .join(ScheduleSnapshot, ScheduleSnapshot.id == SnapshotScheduleEntry.snapshot_id)
                    .join(ActiveScheduleSnapshot, ActiveScheduleSnapshot.snapshot_id == ScheduleSnapshot.id)
                    .where(
                        ActiveScheduleSnapshot.scope.like("all:%"),
                        ScheduleSnapshot.status == "ready",
                        SnapshotScheduleEntry.lesson_date.between(date_from, date_to),
                        ~exists(newer_covering_snapshot),
                        exists(
                            select(1).where(
                                model.snapshot_id == SnapshotScheduleEntry.snapshot_id,
                                model.entry_id == SnapshotScheduleEntry.source_id,
                                getattr(model, column) == value,
                            )
                        ),
                    )
                    .subquery()
                )
                rows = (
                    (
                        await session.execute(
                            select(ranked)
                            .where(ranked.c.rank == 1)
                            .order_by(ranked.c.lesson_date, ranked.c.pair_number, ranked.c.source_id)
                            .limit(limit + 1)
                        )
                    )
                    .mappings()
                    .all()
                )
                if len(rows) > limit:
                    raise ApiError(
                        501,
                        "not_implemented",
                        "Для результата нужна пагинация, которая пока не поддерживается",
                    )
                names: dict[Any, tuple[Any, Any]] = {
                    SnapshotEntryAcademicGroup: (ScheduleGroup, ScheduleGroup.title),
                    SnapshotEntryRoom: (ScheduleRoom, ScheduleRoom.title),
                    SnapshotEntryTeacher: (
                        ScheduleTeacher,
                        func.concat_ws(
                            " ",
                            ScheduleTeacher.last_name,
                            ScheduleTeacher.first_name,
                            ScheduleTeacher.middle_name,
                        ),
                    ),
                }
                dictionary, name_column = names[model]
                name = await session.scalar(select(name_column).where(dictionary.source_id == value))
                ref = Ref(id=value, name=name or value)
                items = []
                for row in rows:
                    if row["pair_number"] is None:
                        raise ApiError(503, "invalid_snapshot", "В снимке отсутствует номер пары")
                    parity = row["week_parity"]
                    if parity not in ("odd", "even", "every"):
                        raise ApiError(503, "invalid_snapshot", "В снимке не указана чётность")
                    items.append(
                        ScheduleEntry(
                            id=row["source_id"],
                            date=row["lesson_date"],
                            pair_number=row["pair_number"],
                            starts_at=minutes_to_time(row["start_minutes"]),
                            ends_at=minutes_to_time(row["end_minutes"]),
                            week_parity=parity,
                            lesson_type=row["lesson_type"],
                            group=ref if group_id else None,
                            teacher=ref if teacher_id else None,
                            room=ref if room_id else None,
                            source=SourceInfo(
                                updated_at=row["source_updated_at"], fetched_at=row["fetched_at"]
                            ),
                        )
                    )
                return ScheduleList(items=items, meta=PageMeta(limit=limit, total=len(items)))
        finally:
            await engine.dispose()
