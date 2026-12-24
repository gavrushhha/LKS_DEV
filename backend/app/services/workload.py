"""Общий расчёт академических часов для API и Excel."""

import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from uuid import UUID

from openpyxl import Workbook  # type: ignore[import-untyped]
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.workload_deps import WorkloadGrant
from app.models.workload import WorkloadFact, WorkloadSnapshot
from app.repositories.workload import load_workload
from app.schemas.workload import (
    WorkloadBreakdown,
    WorkloadDetails,
    WorkloadDiscipline,
    WorkloadHours,
    WorkloadQuery,
    WorkloadResponse,
)


def _hours(items: dict[int, int], events: dict[str, int]) -> WorkloadHours:
    planned = Decimal(sum(items.values())) / 100
    actual = Decimal(sum(events.values()))
    return WorkloadHours(planned_hours=planned, actual_hours=actual, delta_hours=actual - planned)


def _breakdown(
    plan: WorkloadSnapshot, details: WorkloadDetails, facts: list[WorkloadFact], pay: bool
) -> list[WorkloadBreakdown]:
    items: dict[str, dict[int, int]] = defaultdict(dict)
    events: dict[str, dict[str, int]] = defaultdict(dict)
    for key, amount in details.items.items():
        link = details.links.get(key)
        items[link.work_type if link else "unspecified"][key] = amount
    for event in facts:
        events[event.work_type][event.event_id] = event.hours
    result = []
    for kind in sorted(items.keys() | events.keys()):
        hours = _hours(items[kind], events[kind])
        row = WorkloadBreakdown(
            offering_id=plan.offering_id,
            period_id=plan.period_id,
            plan_from=plan.date_from,
            plan_to=plan.date_to,
            work_type=kind,
            hours_plan=hours.planned_hours,
            hours_fact=hours.actual_hours,
            delta=hours.delta_hours,
        )
        if pay:
            links = [details.links[key] for key in items[kind] if key in details.links]
            row.rate = [details.rates[key] for key in sorted({link.assignment for link in links})]
            row.extras = [
                details.supplements[key]
                for key in sorted({key for link in links for key in link.payments})
                if key in details.supplements
            ]
        result.append(row)
    return result


async def calculate_workload(
    session: AsyncSession, query: WorkloadQuery, grant: WorkloadGrant
) -> WorkloadResponse:
    """Сосчитать полные потоки по назначениям и каждую исходную строку один раз в итоге."""
    rows = await load_workload(session, query, grant.offerings)
    start = query.date_from or rows[0][0].date_from
    end = query.date_to or rows[0][0].date_to
    items: dict[int, int] = {}
    events: dict[str, int] = {}
    rates = {}
    supplements = {}
    disciplines = []
    breakdown = []
    periods: dict[UUID, tuple[datetime, date, date]] = {}
    partial = False
    multiple = len({plan.period_id for plan, _, _ in rows}) > 1
    for plan, details, facts in sorted(rows, key=lambda pair: (pair[0].date_from, pair[0].period_id)):
        stamp = (plan.as_of, plan.date_from, plan.date_to)
        if periods.setdefault(plan.period_id, stamp) != stamp:
            raise ApiError(
                503, "workload_outdated", "Данные учебного периода требуют повторной синхронизации"
            )
        if plan.date_to < start or plan.date_from > end:
            continue
        partial |= start > plan.date_from or end < plan.date_to
        details.supplements = {
            key: payment
            for key, payment in details.supplements.items()
            if payment.date_from <= end and (payment.date_to or date.max) >= start
        }
        facts = [fact for fact in facts if start <= fact.lesson_date <= end]
        if not details.items and not facts:
            continue
        if grant.pay and multiple:
            for rate in details.rates.values():
                rate.period_id = plan.period_id
            for payment in details.supplements.values():
                payment.period_id = plan.period_id
        breakdown.extend(_breakdown(plan, details, facts, grant.pay))
        completed = {fact.event_id: fact.hours for fact in facts}
        disciplines.append(
            WorkloadDiscipline(
                offering_id=plan.offering_id,
                curriculum_unit_id=plan.curriculum_unit_id,
                **_hours(details.items, completed).model_dump(),
            )
        )
        items.update(details.items)
        events.update(completed)
        if grant.pay:
            rates.update({(plan.period_id, k): v for k, v in details.rates.items()})
            supplements.update({(plan.period_id, k): v for k, v in details.supplements.items()})
    result = WorkloadResponse(
        teacher_id=query.teacher_id,
        period_id=next(iter(periods)) if len(periods) == 1 else None,
        date_from=start,
        date_to=end,
        as_of=min(stamp[0] for stamp in periods.values()),
        plan_coverage="empty" if not disciplines else ("partial" if partial else "full"),
        breakdown=breakdown,
        disciplines=disciplines,
        totals=_hours(items, events),
    )
    if grant.pay:
        result.rates = list(rates.values())
        result.supplements = list(supplements.values())
    return result


def workload_xlsx(result: WorkloadResponse) -> bytes:
    """Выгрузить уже рассчитанные числовые значения без формул клиента."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Нагрузка"
    sheet.append(
        ["Преподаватель", str(result.teacher_id), "Период", str(result.period_id or "Несколько периодов")]
    )
    sheet.append(["С", result.date_from, "По", result.date_to, result.as_of.isoformat()])
    sheet.append(["Назначение", "Дисциплина", "План, ак. ч", "Факт, ак. ч", "Факт минус план, ак. ч"])
    sheet.freeze_panes = "C4"
    for row in result.disciplines:
        sheet.append(
            [
                str(row.offering_id),
                str(row.curriculum_unit_id),
                row.planned_hours,
                row.actual_hours,
                row.delta_hours,
            ]
        )
    totals = result.totals
    sheet.append(["Итого без повторов", None, totals.planned_hours, totals.actual_hours, totals.delta_hours])
    sheet.column_dimensions["A"].width = 40
    sheet.column_dimensions["B"].width = 40
    sheet.column_dimensions["C"].width = 32
    if result.plan_coverage == "partial":
        sheet["C3"] = "План полных периодов, ак. ч"
        sheet["D3"] = "Факт за выбранные даты, ак. ч"
        sheet["E3"] = "Факт минус полный план, ак. ч"
    sheet.column_dimensions["D"].width = 40
    sheet.column_dimensions["E"].width = 36
    detail = book.create_sheet("Виды работ")
    detail.freeze_panes = "C2"
    detail.append(
        [
            "Назначение",
            "Вид работы",
            "План с",
            "План по",
            "План, ак. ч",
            "Факт за даты, ак. ч",
            "Отклонение, ак. ч",
        ]
    )
    for column, width in zip("ABCDEFG", (40, 28, 16, 16, 18, 24, 22), strict=True):
        detail.column_dimensions[column].width = width
    for item in result.breakdown:
        detail.append(
            [
                str(item.offering_id),
                re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "�", item.work_type),
                item.plan_from,
                item.plan_to,
                item.hours_plan,
                item.hours_fact,
                item.delta,
            ]
        )
        # Даже код вида работы, начинающийся со знака равенства, остаётся текстом.
        detail.cell(detail.max_row, 2).data_type = "s"
    if result.rates is not None and result.supplements is not None:
        _append_pay(book, result)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def _append_pay(book: Workbook, result: WorkloadResponse) -> None:
    rates = book.create_sheet("Ставки")
    rates.append(["Доля ставки", "Доля периода работы"])
    rates.column_dimensions["A"].width = 18
    rates.column_dimensions["B"].width = 28
    if result.period_id is None:
        rates["C1"] = "Учебный период"
        rates.column_dimensions["C"].width = 40
    for rate in result.rates or ():
        rates.append(
            [rate.staff_rate, rate.period_fraction] + ([str(rate.period_id)] if rate.period_id else [])
        )
    payments = book.create_sheet("Доплаты")
    payments.append(["Вид", "С", "По", "Сумма, руб.", "Размер", "Единица"])
    for column, width in zip("ABCDEF", (28, 16, 16, 18, 16, 46), strict=True):
        payments.column_dimensions[column].width = width
    units = {
        "rub": "руб.",
        "base_percent": "% от базового оклада",
        "base_factor": "коэффициент от базового оклада",
        "monthly_fund_percent": "% от месячного фонда оплаты труда",
    }
    if result.period_id is None:
        payments["G1"] = "Учебный период"
        payments.column_dimensions["G"].width = 40
    for payment in result.supplements or ():
        kind = "Компенсационная" if payment.kind == "compensation" else "Стимулирующая"
        payments.append(
            [kind, payment.date_from, payment.date_to, payment.amount_rub, payment.value, units[payment.unit]]
            + ([str(payment.period_id)] if payment.period_id else [])
        )
