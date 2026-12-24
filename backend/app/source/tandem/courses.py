"""Чтение назначений учебной нагрузки по периоду и роли преподавателя."""

from typing import Protocol
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import ApiError
from app.source.tandem.client import TandemClient

_SCOPE = """
SELECT pps.id AS teacher, period.year_id AS year, period.part_id AS term
FROM public.pps_entry_base_t pps
JOIN public.personrole_t role ON role.id = pps.id
CROSS JOIN public.epp_year_part_t period
WHERE replace(lower(role.guid_p), '-', '') = $1
  AND replace(lower(period.guid_p), '-', '') = $2
LIMIT 2
"""

# Повторные строки часов одной части плана не образуют новых закреплений.
_ASSIGNMENTS = """
SELECT DISTINCT plan.id AS plan_id, registry.guid_p AS registry_id, part.guid_p AS part_id,
       registry.title_p AS title, cache.group_id AS group_id
FROM public.epl_ind_plan_t plan
JOIN public.epl_time_item_edu_load_t item ON item.indplan_id = plan.id
JOIN public.epl_ind_plan_2_planned_pps_t link ON link.id = item.eplindplan2plannedppsrel_id
     AND link.indplan_id = plan.id
JOIN public.epl_pl_pps_t planned ON planned.id = link.plannedpps_id AND planned.ppsentry_id = plan.pps_id
JOIN public.epl_pl_pps_time_item_t allocation ON allocation.id = item.eplplannedppstimeitem_id
     AND allocation.pps_id = planned.id
JOIN public.epl_edu_group_time_item_t flow ON flow.id = allocation.timeitem_id
     AND flow.registryelementpart_id = item.eppregistryelementpart_id
JOIN public.epl_edu_group_t grp ON grp.id = flow.edugroup_id AND grp.yearpart_id = item.yearpart_id
     AND grp.registryelementpart_id = item.eppregistryelementpart_id
JOIN public.epp_reg_element_part_t part ON part.id = item.eppregistryelementpart_id
JOIN public.epp_reg_discipline_t discipline ON discipline.id = part.registryelement_id
JOIN public.epp_reg_base_t registry ON registry.id = discipline.id
LEFT JOIN public.eppedugroupcache_t cache ON cache.realedugroup_id = grp.realgroup_id
     AND cache.group_id IS NOT NULL
WHERE plan.pps_id = $1 AND plan.eppyear_id = $2 AND item.yearpart_id = $3
  AND plan.archival_p IS NOT TRUE
LIMIT $4
"""
_LIMIT = 5000


class Assignment(BaseModel):
    """Подтверждённое назначение на часть дисциплины и академическую группу."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    plan_id: int
    registry_id: UUID
    part_id: UUID
    title: str = Field(min_length=1, max_length=500)
    group_id: int = Field(gt=0, le=2**63 - 1)


class CourseSource(Protocol):
    """Источник закреплений за один период."""

    async def read(self, teacher_id: UUID, period_id: UUID) -> list[Assignment]:
        """Прочитать полный снимок одной области или отклонить импорт."""
        ...


class TandemCourseSource:
    """Проекция назначений из того же плана и групп, что и отчёт о нагрузке."""

    def __init__(self, client: TandemClient) -> None:
        """Принять клиент Тандема только для чтения."""
        self._client = client

    async def read(self, teacher_id: UUID, period_id: UUID) -> list[Assignment]:
        """Сверить область и прочитать назначения в едином согласованном снимке."""
        try:
            await self._client.connect()
            async with self._client.read_snapshot() as source:
                keys = await source.fetch(_SCOPE, teacher_id.hex, period_id.hex)
                if len(keys) != 1 or None in keys[0].values():
                    raise ValueError
                scope = keys[0]
                rows = await source.fetch(
                    _ASSIGNMENTS, scope["teacher"], scope["year"], scope["term"], _LIMIT + 1
                )
                if len(rows) > _LIMIT:
                    raise ValueError
                return [Assignment.model_validate(row) for row in rows]
        except (
            ValueError,
            ValidationError,
            OSError,
            TimeoutError,
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
        ) as exc:
            raise ApiError(
                503, "course_source_unavailable", "Не удалось подтвердить снимок закреплений"
            ) from exc
