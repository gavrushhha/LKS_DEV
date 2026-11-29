"""Чтение активного локального снимка для точно заданной области."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import and_, func, literal, select, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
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
from app.source.tandem.schedule_reader import FilterKind


@dataclass(frozen=True)
class SnapshotResult:
    """Время обновления, занятия и курсор следующей страницы готового снимка."""

    snapshot_id: str
    completed_at: datetime
    entries: tuple[SnapshotScheduleEntry, ...]
    next_cursor: tuple[date, str] | None = None


@dataclass(frozen=True)
class SnapshotEntryLink:
    """ID занятия и связанной записи источника."""

    entry_id: str
    kind: str
    source_id: str
    name: str | None


async def read_snapshot_links(
    session: AsyncSession,
    snapshot_id: UUID,
    *,
    entry_ids: Sequence[str] | None = None,
) -> tuple[SnapshotEntryLink, ...]:
    """Прочитать связи занятий одного снимка с преподавателями, аудиториями и учебными группами."""
    entry_id_list: tuple[str, ...] | None = None
    if entry_ids is not None:
        if not entry_ids:
            return ()
        entry_id_list = tuple(entry_ids)

    teacher_stmt = (
        select(
            SnapshotEntryTeacher.entry_id,
            literal("teacher"),
            SnapshotEntryTeacher.teacher_id,
            func.nullif(
                func.concat_ws(
                    " ",
                    func.nullif(func.trim(ScheduleTeacher.last_name), ""),
                    func.nullif(func.trim(ScheduleTeacher.first_name), ""),
                    func.nullif(func.trim(ScheduleTeacher.middle_name), ""),
                ),
                "",
            ),
        )
        .outerjoin(ScheduleTeacher, ScheduleTeacher.source_id == SnapshotEntryTeacher.teacher_id)
        .where(SnapshotEntryTeacher.snapshot_id == snapshot_id)
    )
    room_stmt = (
        select(
            SnapshotEntryRoom.entry_id,
            literal("room"),
            SnapshotEntryRoom.room_id,
            func.coalesce(func.nullif(ScheduleRoom.title, ""), func.nullif(ScheduleRoom.number, "")),
        )
        .outerjoin(ScheduleRoom, ScheduleRoom.source_id == SnapshotEntryRoom.room_id)
        .where(SnapshotEntryRoom.snapshot_id == snapshot_id)
    )
    study_group_stmt = select(
        SnapshotEntryStudyGroup.entry_id,
        literal("study_group"),
        SnapshotEntryStudyGroup.study_group_id,
        literal(None),
    ).where(SnapshotEntryStudyGroup.snapshot_id == snapshot_id)
    academic_group_stmt = (
        select(
            SnapshotEntryAcademicGroup.entry_id,
            literal("academic_group"),
            SnapshotEntryAcademicGroup.group_id,
            func.coalesce(func.nullif(ScheduleGroup.title, ""), func.nullif(ScheduleGroup.short_title, "")),
        )
        .outerjoin(ScheduleGroup, ScheduleGroup.source_id == SnapshotEntryAcademicGroup.group_id)
        .where(SnapshotEntryAcademicGroup.snapshot_id == snapshot_id)
    )
    discipline_stmt = (
        select(
            SnapshotEntryDiscipline.entry_id,
            literal("discipline"),
            SnapshotEntryDiscipline.discipline_id,
            func.nullif(ScheduleDiscipline.title, ""),
        )
        .outerjoin(ScheduleDiscipline, ScheduleDiscipline.source_id == SnapshotEntryDiscipline.discipline_id)
        .where(SnapshotEntryDiscipline.snapshot_id == snapshot_id)
    )
    if entry_id_list is not None:
        teacher_stmt = teacher_stmt.where(SnapshotEntryTeacher.entry_id.in_(entry_id_list))
        room_stmt = room_stmt.where(SnapshotEntryRoom.entry_id.in_(entry_id_list))
        study_group_stmt = study_group_stmt.where(SnapshotEntryStudyGroup.entry_id.in_(entry_id_list))
        academic_group_stmt = academic_group_stmt.where(
            SnapshotEntryAcademicGroup.entry_id.in_(entry_id_list)
        )
        discipline_stmt = discipline_stmt.where(SnapshotEntryDiscipline.entry_id.in_(entry_id_list))

    query = union_all(teacher_stmt, room_stmt, study_group_stmt, academic_group_stmt, discipline_stmt)
    rows = (await session.execute(query)).all()
    return tuple(
        SnapshotEntryLink(entry_id=row[0], kind=row[1], source_id=row[2], name=row[3]) for row in rows
    )


def _validate_pagination(after_date: date | None, after_id: str | None, limit: int) -> None:
    """Проверить параметры курсорной пагинации перед выполнением запроса."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("Размер страницы должен быть от 1 до 200")
    if after_date is not None and (isinstance(after_date, datetime) or not isinstance(after_date, date)):
        raise ValueError("Некорректная дата курсора")
    if after_id is not None:
        if not isinstance(after_id, str) or not after_id or len(after_id) > 64:
            raise ValueError("Некорректный курсор")
        if after_date is None:
            raise ValueError("Для курсора after_id требуется after_date")


async def read_schedule_snapshot(
    session: AsyncSession,
    kind: FilterKind,
    source_id: int,
    date_from: date,
    date_to: date,
    *,
    after_date: date | None = None,
    after_id: str | None = None,
    expected_snapshot_id: str | None = None,
    limit: int = 200,
) -> SnapshotResult | None:
    """Прочитать готовый снимок по точной области; None означает отсутствие снимка."""
    if kind not in ("group", "teacher", "room", "student"):
        raise ValueError("Неизвестный фильтр расписания")
    if isinstance(source_id, bool) or not isinstance(source_id, int) or source_id <= 0:
        raise ValueError("Идентификатор должен быть положительным целым числом")
    if date_to < date_from or (date_to - date_from).days >= settings.allowed_period_days:
        raise ValueError("Недопустимый период расписания")
    scope = f"{kind}:{source_id}:{date_from.isoformat()}:{date_to.isoformat()}"
    return await _read_scope(
        session,
        scope,
        after_date=after_date,
        after_id=after_id,
        expected_snapshot_id=expected_snapshot_id,
        limit=limit,
    )


async def read_all_schedule_snapshot(
    session: AsyncSession,
    date_from: date,
    date_to: date,
    *,
    after_date: date | None = None,
    after_id: str | None = None,
    expected_snapshot_id: str | None = None,
    limit: int = 200,
) -> SnapshotResult | None:
    """Прочитать полный готовый снимок за точный период."""
    if date_to < date_from or (date_to - date_from).days >= settings.allowed_period_days:
        raise ValueError("Недопустимый период расписания")
    return await _read_scope(
        session,
        f"all:{date_from.isoformat()}:{date_to.isoformat()}",
        after_date=after_date,
        after_id=after_id,
        expected_snapshot_id=expected_snapshot_id,
        limit=limit,
    )


async def _read_scope(
    session: AsyncSession,
    scope: str,
    *,
    after_date: date | None = None,
    after_id: str | None = None,
    expected_snapshot_id: str | None = None,
    limit: int = 200,
) -> SnapshotResult | None:
    """Прочитать опубликованный снимок указанной области."""
    _validate_pagination(after_date, after_id, limit)
    if after_date is not None and not expected_snapshot_id:
        raise ValueError("Для продолжения чтения требуется ID снимка")
    snapshot_stmt = (
        select(ScheduleSnapshot)
        .join(ActiveScheduleSnapshot, ActiveScheduleSnapshot.snapshot_id == ScheduleSnapshot.id)
        .where(
            and_(
                ActiveScheduleSnapshot.scope == scope,
                ScheduleSnapshot.scope == scope,
                ScheduleSnapshot.status == "ready",
                ScheduleSnapshot.completed_at.is_not(None),
            )
        )
    )
    snapshot = (await session.execute(snapshot_stmt)).scalar_one_or_none()
    if snapshot is None:
        return None
    if expected_snapshot_id is not None and str(snapshot.id) != expected_snapshot_id:
        raise ValueError("Снимок изменился; начните чтение заново")
    assert snapshot.completed_at is not None

    entries_stmt = (
        select(SnapshotScheduleEntry)
        .where(SnapshotScheduleEntry.snapshot_id == snapshot.id)
        .order_by(SnapshotScheduleEntry.lesson_date, SnapshotScheduleEntry.source_id)
        .limit(limit + 1)
    )
    if after_date is not None:
        entries_stmt = entries_stmt.where(
            tuple_(SnapshotScheduleEntry.lesson_date, SnapshotScheduleEntry.source_id)
            > (after_date, after_id or "")
        )
    rows = list((await session.execute(entries_stmt)).scalars().all())
    has_next = len(rows) > limit
    page = tuple(rows[:limit])
    next_cursor: tuple[date, str] | None = (page[-1].lesson_date, page[-1].source_id) if has_next else None
    return SnapshotResult(
        snapshot_id=str(snapshot.id),
        completed_at=snapshot.completed_at,
        entries=page,
        next_cursor=next_cursor,
    )
