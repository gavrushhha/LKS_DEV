"""Общий расчёт академических часов для API и Excel."""

from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook  # type: ignore[import-untyped]
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.workload_deps import WorkloadGrant
from app.repositories.workload import load_workload
from app.schemas.workload import (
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


async def calculate_workload(
    session: AsyncSession, query: WorkloadQuery, grant: WorkloadGrant
) -> WorkloadResponse:
    """Сосчитать полные потоки по назначениям и каждую исходную строку один раз в итоге."""
    rows = await load_workload(session, query, grant.offerings)
    first = rows[0][0]
    items: dict[int, int] = {}
    events: dict[str, int] = {}
    rates = {}
    supplements = {}
    disciplines = []
    for plan, facts in rows:
        if (plan.as_of, plan.date_from, plan.date_to) != (first.as_of, first.date_from, first.date_to):
            raise ApiError(
                503, "workload_outdated", "Данные учебного периода требуют повторной синхронизации"
            )
        details = WorkloadDetails.model_validate(plan.details)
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
            rates.update(details.rates)
            supplements.update(details.supplements)
    result = WorkloadResponse(
        teacher_id=query.teacher_id,
        period_id=query.period_id,
        date_from=first.date_from,
        date_to=first.date_to,
        as_of=first.as_of,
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
    sheet.append(["Преподаватель", str(result.teacher_id), "Период", str(result.period_id)])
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
    sheet.column_dimensions["C"].width = 18
    sheet.column_dimensions["D"].width = 40
    sheet.column_dimensions["E"].width = 36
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
    for rate in result.rates or ():
        rates.append([rate.staff_rate, rate.period_fraction])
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
    for payment in result.supplements or ():
        kind = "Компенсационная" if payment.kind == "compensation" else "Стимулирующая"
        payments.append(
            [kind, payment.date_from, payment.date_to, payment.amount_rub, payment.value, units[payment.unit]]
        )
