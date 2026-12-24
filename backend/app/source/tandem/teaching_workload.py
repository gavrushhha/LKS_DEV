"""Плановые часы, условия назначений и завершённые события актуального расписания."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from app.core.errors import ApiError
from app.schemas.workload import WorkloadDetails, WorkloadRate, WorkloadSupplement
from app.source.tandem.client import TandemReadSnapshot
from app.source.tandem.queries import WORKLOAD_EVENTS_CTE
from app.source.tandem.workload import select_workload

_LIMIT = 10_000
_CALENDAR = """
SELECT y.starteducationdate_p AS first_day, min(w.datefrom_p)::date AS first_week,
       max(w.dateto_p)::date AS last_day
FROM public.epp_year_part_t p
JOIN public.epp_year_epp_t y ON y.id=p.year_id
JOIN public.epp_c_week_characteristics_t w ON w.eppyear_id=y.id
WHERE replace(lower(p.guid_p), '-', '') = $1
GROUP BY p.id, y.starteducationdate_p
LIMIT 2
"""
_PLAN = """
SELECT i.id, i.timeamountaslong_p AS amount, part.guid_p AS part_guid, registry.guid_p AS registry_guid,
       p.id AS assignment, p.employeepost_id AS post,
       p.staffrateaslong_p AS staff_rate, p.workperiodrateaslong_p AS period_fraction
FROM public.epl_time_item_edu_load_t i
JOIN public.epp_reg_element_part_t part ON part.id = i.eppregistryelementpart_id
JOIN public.epp_reg_base_t registry ON registry.id = part.registryelement_id
JOIN public.epl_ind_plan_2_planned_pps_t l ON l.id = i.eplindplan2plannedppsrel_id
JOIN public.epl_pl_pps_t p ON p.id = l.plannedpps_id
WHERE i.id = ANY($1::bigint[])
ORDER BY i.id
"""

_SUPPLEMENTS = """
SELECT ep.id, ep.begindate_p AS date_from, ep.enddate_p AS date_to,
       ep.amount_p::numeric AS amount_rub, ep.paymentvalue_p::numeric AS value,
       CASE t.code_p WHEN '3' THEN 'compensation' WHEN '5' THEN 'incentive' END AS kind,
       CASE u.code_p WHEN '1' THEN 'rub' WHEN '2' THEN 'base_percent'
           WHEN '3' THEN 'base_factor' WHEN '4' THEN 'monthly_fund_percent' END AS unit
FROM public.employeepayment_t ep
JOIN public.payment_t p ON p.id = ep.payment_id
JOIN public.paymenttype_t t ON t.id = p.type_id
LEFT JOIN public.paymentunit_t u ON u.id = p.paymentunit_id
WHERE ep.employeepost_id = ANY($1::bigint[]) AND t.code_p IN ('3', '5')
  AND ep.begindate_p <= $3 AND (ep.enddate_p IS NULL OR ep.enddate_p >= $2)
ORDER BY ep.id
LIMIT $4
"""

_EVENTS = """
__WORKLOAD_EVENTS_CTE__
SELECT e.id, e.date_p, e.starttime_p, e.endtime_p, bell.periodduration_p AS hours,
       b.starttime_p AS bell_start, b.endtime_p AS bell_end
FROM public.ttevent_t e
LEFT JOIN public.sc_bell_entry b ON b.id = e.bellentry_id AND b.schedule_id = e.bell_id
LEFT JOIN public.sc_bell bell ON bell.id = b.schedule_id
WHERE EXISTS (SELECT 1 FROM public.ttevent2pps_t p WHERE p.event_id = e.id AND p.pps_id = $5)
  AND EXISTS (
      SELECT 1 FROM matched_event_ids eg
      JOIN public.epp_real_edu_group_t g ON g.id = eg.realedugroup_id
      JOIN public.epp_year_part_t yp ON yp.id = g.yearpart_id
      WHERE eg.id = e.id AND g.activitypart_id = $4
        AND replace(lower(yp.guid_p), '-', '') = $6
  )
ORDER BY e.id
LIMIT $7
""".replace("__WORKLOAD_EVENTS_CTE__", WORKLOAD_EVENTS_CTE)


@dataclass(frozen=True)
class CompletedEvent:
    """Завершённое занятие с подтверждённой длительностью."""

    event_id: str
    lesson_date: date
    hours: int


def _unmapped() -> ApiError:
    return ApiError(503, "workload_unmapped", "Не подтверждены связи или единицы учебной нагрузки")


async def validate_period(
    snapshot: TandemReadSnapshot,
    period_id: UUID,
    date_from: date,
    date_to: date,
) -> None:
    """Проверить принадлежность обеих границ календарю учебного года выбранной части."""
    calendars = await snapshot.fetch(_CALENDAR, period_id.hex)
    if len(calendars) != 1 or None in calendars[0].values():
        raise _unmapped()
    calendar = calendars[0]
    if not max(calendar["first_day"], calendar["first_week"]) <= date_from <= date_to <= calendar["last_day"]:
        raise ApiError(422, "workload_period_outside_year", "Период выходит за границы учебного года")


async def read_teaching_workload(
    snapshot: TandemReadSnapshot,
    teacher_id: UUID,
    period_id: UUID,
    curriculum_unit_id: UUID,
    group_id: str,
    date_from: date,
    date_to: date,
    as_of: datetime,
) -> tuple[WorkloadDetails, list[CompletedEvent]]:
    """Прочитать нагрузку по подтверждённой реализации в едином снимке Тандема."""
    if (
        not group_id.isascii()
        or not group_id.isdecimal()
        or group_id.startswith("0")
        or int(group_id) > 2**63 - 1
    ):
        raise _unmapped()
    selected = await select_workload(snapshot, teacher_id, curriculum_unit_id, period_id, int(group_id))
    rows = await snapshot.fetch(_PLAN, selected.items)
    items = {row["id"]: row["amount"] for row in rows}
    if len(items) != len(selected.items) or None in items.values():
        raise _unmapped()
    rates = {}
    posts = set()
    for row in rows:
        staff = row["staff_rate"]
        if row["period_fraction"] is None:
            raise _unmapped()
        rates[row["assignment"]] = WorkloadRate(
            staff_rate=Decimal(staff) / 10_000 if staff is not None else None,
            period_fraction=Decimal(row["period_fraction"]) / 10_000,
        )
        if row["post"] is not None:
            posts.add(row["post"])
    payments = (
        await snapshot.fetch(_SUPPLEMENTS, sorted(posts), date_from, date_to, _LIMIT + 1) if posts else []
    )
    if len(payments) > _LIMIT:
        raise _unmapped()
    details = WorkloadDetails(
        part=rows[0]["part_guid"],
        registry=rows[0]["registry_guid"],
        items=items,
        rates=rates,
        supplements={row["id"]: WorkloadSupplement.model_validate(row) for row in payments},
    )
    events = []
    if date_from <= as_of.date():
        entries = await snapshot.fetch(
            _EVENTS,
            int(group_id),
            date_from,
            min(as_of.date(), date_to),
            selected.part,
            selected.teacher,
            period_id.hex,
            _LIMIT + 1,
        )
        if len(entries) > _LIMIT:
            raise _unmapped()
        for entry in entries:
            start, end, hours = entry["starttime_p"], entry["endtime_p"], entry["hours"]
            if start is None or end is None or not 0 <= start < end <= 1440:
                raise _unmapped()
            if entry["date_p"] == as_of.date() and end > as_of.hour * 60 + as_of.minute:
                continue
            if (start, end) != (entry["bell_start"], entry["bell_end"]) or not hours or hours < 0:
                raise _unmapped()
            events.append(CompletedEvent(str(entry["id"]), entry["date_p"], hours))
    return details, events
