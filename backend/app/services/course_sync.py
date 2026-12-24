"""Синхронизация закреплений без переназначения идентификаторов журнала."""

from collections import defaultdict
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.courses import DisciplineOffering
from app.models.journal import Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.source.tandem.courses import CourseSource


def _conflict() -> ApiError:
    return ApiError(409, "course_mapping_conflict", "Неоднозначная привязка дисциплины")


async def sync_courses(session: AsyncSession, source: CourseSource, teacher_id: UUID, period_id: UUID) -> int:
    """Обновить привязки в транзакции вызывающего, сохранив старые UUID и историю."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"lks.courses:{teacher_id}:{period_id}"},
    )
    assignments = await source.read(teacher_id, period_id)
    groups = {str(row.group_id) for row in assignments}
    known = await session.scalars(select(ScheduleGroup.source_id).where(ScheduleGroup.source_id.in_(groups)))
    if groups != set(known):
        raise ApiError(409, "course_group_missing", "Сначала синхронизируйте справочник групп")
    existing = await session.execute(
        select(Offering, DisciplineOffering)
        .outerjoin(DisciplineOffering, DisciplineOffering.offering_id == Offering.id)
        .where(Offering.teacher_id == teacher_id, Offering.period_id == period_id)
        .order_by(Offering.id)
        .with_for_update(of=Offering)
    )
    by_unit: dict[tuple[str, UUID], set[UUID]] = defaultdict(set)
    bindings: dict[UUID, DisciplineOffering] = {}
    for offering, binding in existing:
        by_unit[offering.group_id, offering.curriculum_unit_id].add(offering.id)
        if binding is not None:
            bindings[offering.id] = binding
            by_unit[offering.group_id, binding.registry_id].add(offering.id)
            by_unit[offering.group_id, binding.part_id].add(offering.id)

    selected: set[UUID] = set()
    units: set[tuple[str, UUID]] = set()
    new_offerings: list[Offering] = []
    new_bindings: list[DisciplineOffering] = []
    for row in assignments:
        group = str(row.group_id)
        keys = {(group, row.registry_id), (group, row.part_id)}
        candidates = by_unit[group, row.registry_id] | by_unit[group, row.part_id]
        if len(candidates) > 1 or units.intersection(keys):
            raise _conflict()
        units.update(keys)
        if candidates:
            identifier = candidates.pop()
        else:
            identifier = uuid4()
            new_offerings.append(
                Offering(
                    id=identifier,
                    teacher_id=teacher_id,
                    period_id=period_id,
                    group_id=group,
                    curriculum_unit_id=row.registry_id,
                )
            )
        if identifier in selected:
            raise _conflict()
        selected.add(identifier)
        previous = bindings.get(identifier)
        if previous is not None:
            if (previous.registry_id, previous.part_id) != (row.registry_id, row.part_id):
                raise _conflict()
            previous.title = row.title
        else:
            new_bindings.append(
                DisciplineOffering(
                    offering_id=identifier,
                    registry_id=row.registry_id,
                    part_id=row.part_id,
                    title=row.title,
                    active=True,
                )
            )
    for identifier, previous in bindings.items():
        active = identifier in selected
        if previous.active != active:
            # Возврат того же UUID после снятия не должен оживлять прежнюю нагрузку.
            previous.binding_revision += 1
            previous.active = active
    await session.flush()
    if new_offerings:
        # Изменения из Тандема не должны попадать обратно в исходящую очередь.
        capture = await session.scalar(text("SELECT current_setting('lks.tandem_capture', true)"))
        await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        session.add_all(new_offerings)
        await session.flush()
        await session.execute(
            text("SELECT set_config('lks.tandem_capture', :value, true)"), {"value": capture or ""}
        )
    session.add_all(new_bindings)
    await session.flush()
    return len(selected)
