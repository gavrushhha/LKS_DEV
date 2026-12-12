"""Преобразование локальной записи в операцию REST-адаптера мастер-системы."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.tandem.bindings import Binding, get_binding
from app.integrations.tandem.catalog import validate_field
from app.integrations.tandem.client import BusError, BusMutation, TandemBusClient
from app.models.tandem_outbox import TandemOutbox

_RESULT = "trJournalGroupEventStudentResult"
_SHARED = {"grade": ("value", "gradeAsLong"), "attendance": ("status", "absent")}


def _configured_value(binding: Binding, column: str, value: object) -> object:
    key = str(value).lower() if isinstance(value, bool) else str(value)
    try:
        return binding.values[column][key]
    except KeyError:
        raise BusError("Нет согласованного преобразования значения для шины") from None


def _result_fields(
    event: TandemOutbox, binding: Binding, remote: dict[str, object] | None
) -> dict[str, object]:
    if (
        binding.entity != _RESULT
        or not event.payload.get("lesson_id")
        or not event.payload.get("student_id")
        or not all(binding.references.get(key) for key in ("eventID", "studentID"))
    ):
        raise BusError("Для результата нужны привязки занятия и студента в журнале")
    column, attribute = _SHARED[event.source_table]
    if event.operation == "delete":
        if remote is None:
            return {}
        clear = binding.values.get("delete", {})
        changes: dict[str, object] = {}
        for owned in (attribute, *binding.fields.values()):
            if remote.get(owned) is not None:
                if owned not in clear:
                    raise BusError("Для удаления части результата требуется правило очистки атрибута")
                validate_field(binding.entity, owned, clear[owned])
                changes[owned] = clear[owned]
        return changes
    value = _configured_value(binding, column, event.payload.get(column))
    validate_field(binding.entity, attribute, value)
    return {attribute: value, **_fields(event, binding)}


def _fields(event: TandemOutbox, binding: Binding) -> dict[str, object]:
    if not binding.fields and not binding.references:
        raise BusError("Для записи не настроены поля или ссылки шины")
    if binding.entity == "trJournalGroupEvent" and not binding.references.get("journalGroupID"):
        raise BusError("Для занятия отсутствует привязка группы журнала")
    fields: dict[str, object] = {}
    for column, attribute in binding.fields.items():
        if column not in event.payload:
            raise BusError("Снимок записи не содержит настроенной колонки")
        value = event.payload[column]
        if column in binding.values:
            value = _configured_value(binding, column, value)
        validate_field(binding.entity, attribute, value)
        fields[attribute] = value
    return fields


async def resolve(session: AsyncSession, event: TandemOutbox, client: TandemBusClient) -> BusMutation | None:
    """Построить полную запись НСИ. При повторной доставке сверить состояние по внешнему GUID."""
    binding = get_binding(event.source_table, event.record_id, event.payload)
    if event.source_table == "statement":
        if event.operation == "delete":
            raise BusError("Удаление мастер-ведомости через локальную проекцию не разрешено")
        if str(binding.target_id) != event.payload.get("source_guid"):
            raise BusError("GUID привязки не совпадает с внешней идентичностью ведомости")
    # Одна удалённая запись может иметь два локальных источника. Блокировка действует
    # до завершения HTTP-записи и фиксации результата доставки текущим обработчиком.
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:target, 0))"),
            {"target": f"lks.tandem:{binding.entity}:{binding.target_id}"},
        )
    remote = await client.retrieve(binding.entity, binding.target_id)
    if event.source_table == "statement" and remote is None:
        raise BusError("Мастер-ведомость отсутствует в НСИ; локальное создание не разрешено")
    if remote is not None and any(remote.get(k) != v for k, v in binding.references.items()):
        raise BusError("Ссылки удалённой записи расходятся с настроенной привязкой")
    if event.source_table in _SHARED:
        fields = _result_fields(event, binding, remote)
        if not fields:
            return None
    elif event.operation == "delete":
        if binding.entity == _RESULT:
            raise BusError("Целую запись результата студента удалять нельзя")
        return None if remote is None else BusMutation("delete", binding.entity, binding.target_id, {})
    else:
        if binding.entity == _RESULT:
            raise BusError("Результат студента требует отдельного правила записи")
        fields = _fields(event, binding)
    if remote is None:
        if not binding.allow_create:
            raise BusError("Настроенный результат отсутствует в НСИ, создание не разрешено")
        return BusMutation("insert", binding.entity, binding.target_id, {**binding.references, **fields})
    if all(
        key in remote and type(remote[key]) is type(value) and remote[key] == value
        for key, value in fields.items()
    ):
        return None
    return BusMutation("update", binding.entity, binding.target_id, {**remote, **fields})
